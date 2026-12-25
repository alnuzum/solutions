"""The deals of a name in Bitrix24: several names are looked for in a few batches, and what is found is what a
request for each list used to find."""

import random
from typing import Any

import httpx
import pytest

from alnuzum_crm.base import CRM, cut, dec, hits_in_order, search_text
from alnuzum_crm.bitrix24 import DEAL_FIELDS, LISTS, Bitrix24, _person, _semantic
from alnuzum_crm.errors import CrmError, CrmPermissionError, CrmRateLimited, CrmUnavailable, CrmUnsupported
from alnuzum_crm.http import ANSWER_TOO_LARGE, MAX_ANSWER, RetryPolicy
from alnuzum_crm.testing import NO_METHOD, Failure, MemoryPortal
from alnuzum_crm.types import DealHit

HOOK = "https://example.bitrix24.ru/rest/1/WEBHOOKTOKEN/"
FIRST = ["Анна", "Дилшод", "Алишер", "Ann", "Dilshod", "Лола"]
LAST = ["Расулов", "Каримов", "Rasulov", "Ли", "Lee", "Ромашкина"]
BRANDS = ["Ромашка", "Romashka", "Навруз Строй", "Navruz Stroy", "Бахор", "Ли и Ко", "Lola"]


def adapter(portal: httpx.AsyncBaseTransport, retries: int = 0) -> Bitrix24:
    retry = RetryPolicy(max_retries=retries, backoff=0.001)
    return Bitrix24(HOOK, rate=100_000, retry=retry, transport=portal)


async def one_by_one(crm: Bitrix24, query: str, limit: int) -> list[DealHit]:
    """``find_deals`` as it was until 25.12.2026: every list a request of its own. Kept to compare with."""
    text = search_text(query)
    if len(text) < 2:
        return []
    by_title = await crm._list("crm.deal.list", {"filter": {"%TITLE": text}, "select": DEAL_FIELDS}, limit)
    companies = await crm._list("crm.company.list", {"filter": {"%TITLE": text}, "select": ["ID"]}, 10)
    by_company = (
        await crm._list(
            "crm.deal.list",
            {"filter": {"COMPANY_ID": [int(c["ID"]) for c in companies]}, "select": DEAL_FIELDS},
            limit,
        )
        if companies
        else []
    )
    words = text.split()
    filters: list[dict[str, str]] = [{"%NAME": text}, {"%LAST_NAME": text}]
    if len(words) >= 2:
        filters.append({"%NAME": words[0], "%LAST_NAME": words[-1]})
    people: dict[str, None] = {}
    for flt in filters:
        for c in await crm._list("crm.contact.list", {"filter": flt, "select": ["ID"]}, 10):
            people[c["ID"]] = None
    by_contact = (
        await crm._list(
            "crm.deal.list",
            {"filter": {"CONTACT_ID": [int(i) for i in people]}, "select": DEAL_FIELDS},
            limit,
        )
        if people
        else []
    )
    rows = by_title + by_company + by_contact
    names = await crm._titles(
        "crm.company.list",
        {r["COMPANY_ID"] for r in rows if int(r.get("COMPANY_ID") or 0)},
        lambda r: cut(r.get("TITLE")),
    )
    persons = await crm._titles(
        "crm.contact.list", {r["CONTACT_ID"] for r in rows if int(r.get("CONTACT_ID") or 0)}, _person
    )

    def hit(by: str, r: dict[str, Any]) -> DealHit:
        return DealHit(
            r["ID"],
            cut(r.get("TITLE")),
            names.get(r.get("COMPANY_ID") or ""),
            persons.get(r.get("CONTACT_ID") or ""),
            r.get("STAGE_ID") or None,
            dec(r.get("OPPORTUNITY")),
            _semantic(r.get("STAGE_SEMANTIC_ID")),
            by,
        )

    return hits_in_order(
        [
            [hit("title", r) for r in by_title],
            [hit("company", r) for r in by_company],
            [hit("contact", r) for r in by_contact],
        ],
        limit,
    )


def random_search(seed: int) -> tuple[MemoryPortal, list[str], int]:
    """A portal, names to look for and how many deals of each. Few names and many records, so that a name is
    in titles, companies and people at once; companies and contacts that are gone, deals without either, and
    on some portals rows without an id, for which a list goes on to its next page."""
    rnd = random.Random(seed)
    broken = rnd.choice([0.0, 0.1, 0.95, 0.95])
    brands = rnd.sample(BRANDS, rnd.choice([1, 2, 7]))
    owners = rnd.choice([5, 99])

    def number(i: int) -> str | None:
        return None if rnd.random() < broken else str(i)

    companies = [{"ID": number(i), "TITLE": rnd.choice(brands)} for i in range(1, rnd.randint(2, 90))]
    contacts = [
        {"ID": number(i), "NAME": rnd.choice(FIRST), "LAST_NAME": rnd.choice([*LAST, None])}
        for i in range(1, rnd.randint(2, 90))
    ]
    deals = [
        {
            "ID": number(i),
            "TITLE": rnd.choice([rnd.choice(brands), rnd.choice(LAST), "Заказ", ""]) + f" {i % 7}",
            "STAGE_ID": rnd.choice(["NEW", "C3:WON", ""]),
            "STAGE_SEMANTIC_ID": rnd.choice(["P", "S", "F"]),
            "OPPORTUNITY": rnd.choice(["100.00", "0", None, "x"]),
            "COMPANY_ID": rnd.choice(["0", None, str(rnd.randint(1, owners))]),
            "CONTACT_ID": rnd.choice(["0", None, str(rnd.randint(1, owners))]),
        }
        for i in range(1, rnd.choice([9, 900, 1800]))
    ]
    for rows in (companies, contacts, deals):
        rnd.shuffle(rows)
    whole = f"{rnd.choice(FIRST)} {rnd.choice(LAST)}"
    pool = [
        whole,
        whole.upper(),
        rnd.choice(LAST),
        *brands,
        "ром",
        "нет такого",
        rnd.choice(["", "x"]),
        " Ли  ",
    ]
    tables = {"crm.deal.list": deals, "crm.company.list": companies, "crm.contact.list": contacts}
    return MemoryPortal(tables), rnd.choices(pool, k=rnd.randint(1, 8)), rnd.choice([1, 8, 12, 16])


@pytest.mark.parametrize("seed", range(60))
async def test_the_batches_find_what_a_request_for_each_list_found(seed: int) -> None:
    portal, names, limit = random_search(seed)
    async with adapter(portal) as crm:
        was = [await one_by_one(crm, name, limit) for name in names]
        single = len(portal.asked)
        assert await crm.find_deals_each(names, limit=limit) == was
        assert set(portal.asked[single:]) <= {"batch"}
        assert [await crm.find_deals(name, limit=limit) for name in names] == was
        assert await CRM.find_deals_each(crm, names, limit=limit) == was  # as in a CRM without batches


async def test_the_random_portals_have_what_is_compared() -> None:
    """Names found in each of the three ways and names of nobody, lists that go on to another page."""
    pages, found = 0, set()
    for seed in range(60):
        portal, names, limit = random_search(seed)
        async with adapter(portal) as crm:
            for hits in await crm.find_deals_each(names, limit=limit):
                found |= {hit.by for hit in hits} or {"nobody"}
        pages += any(int(params["start"]) > 0 for _, params in portal.read)
    assert found == {"title", "company", "contact", "nobody"}
    assert pages >= 5


def shop() -> MemoryPortal:
    """One company and one contact, a deal of each and one that has the name in its title."""
    deal = {"STAGE_ID": "NEW", "STAGE_SEMANTIC_ID": "P", "OPPORTUNITY": "5"}
    return MemoryPortal(
        {
            "crm.company.list": [{"ID": "1", "TITLE": "Ромашка"}],
            "crm.contact.list": [{"ID": "2", "NAME": "Анна", "LAST_NAME": "Ли"}],
            "crm.deal.list": [
                {"ID": "7", "TITLE": "Ромашка: окна", "COMPANY_ID": "0", "CONTACT_ID": None, **deal},
                {"ID": "8", "TITLE": "Заказ", "COMPANY_ID": "1", "CONTACT_ID": "2", **deal},
            ],
        }
    )


async def test_ten_names_take_four_requests() -> None:
    portal = shop()
    names = ["Ромашка", "Romashka", "Анна Ли", "Anna Li", *(f"Имя {i}" for i in range(6))]
    async with adapter(portal) as crm:
        found = await crm.find_deals_each(names, limit=12)
    assert [(h.id, h.by, h.company, h.contact) for h in found[0]] == [
        ("7", "title", None, None),
        ("8", "company", "Ромашка", "Анна Ли"),
    ]
    assert [(h.id, h.by) for h in found[2]] == [("8", "contact")]
    assert [bool(hits) for hits in found] == [True, False, True, *[False] * 7]
    # 48 searches in two batches, the deals of the company and of the contact, their names
    assert portal.asked == ["batch"] * 4 and LISTS == 25


async def test_one_name_takes_three_requests_and_an_unknown_one_a_single_request() -> None:
    portal = shop()
    async with adapter(portal) as crm:
        assert [h.id for h in await crm.find_deals("Ромашка")] == ["7", "8"]
        assert portal.asked == ["batch"] * 3
        assert await crm.find_deals("Нет такой") == []
        assert portal.asked == ["batch"] * 4  # where every part of the answer is []
        assert await crm.find_deals_each([]) == [] and await crm.find_deals_each(["", "x"]) == [[], []]
        assert portal.asked == ["batch"] * 4


@pytest.mark.parametrize(
    ("failure", "kind", "code"),
    [
        ((404, NO_METHOD), CrmUnsupported, "lacks:crm.contact.list"),
        ((403, {"error": "ACCESS_DENIED"}), CrmPermissionError, "ACCESS_DENIED"),
    ],
)
async def test_a_search_that_fails_inside_a_batch_is_not_nobody_found(
    failure: Failure, kind: type[CrmError], code: str
) -> None:
    portal = shop()
    portal.fails = lambda method, _params: failure if method == "crm.contact.list" else None
    async with adapter(portal, retries=4) as crm:
        with pytest.raises(kind) as err:
            await crm.find_deals_each(["Ромашка", "Romashka"])
    assert err.value.code == code
    assert portal.asked == ["batch"]  # it would answer the same again


@pytest.mark.parametrize(("lasts", "found"), [(1, True), (2, True), (3, False)])
async def test_a_search_the_portal_was_too_busy_for_is_asked_again_alone(lasts: int, found: bool) -> None:
    portal = shop()
    left = [lasts]

    def fails(method: str, _params: dict[str, Any]) -> Failure | None:
        if method != "crm.company.list" or not left[0]:
            return None
        left[0] -= 1
        return 503, {"error": "QUERY_LIMIT_EXCEEDED", "error_description": "Too many requests"}

    portal.fails = fails
    async with adapter(portal, retries=4) as crm:
        if found:
            assert [h.id for h in await crm.find_deals("Ромашка")] == ["7", "8"]
            assert portal.asked == ["batch"] * (3 + lasts)
            again = [method for method, _ in portal.read[4 : 4 + lasts]]
            assert again == ["crm.company.list"] * lasts
        else:
            with pytest.raises(CrmRateLimited):
                await crm.find_deals("Ромашка")


class Heavy(MemoryPortal):
    """A portal whose answers are over the limit for more than ``most`` lists in one request."""

    most = 3

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        before = len(self.read)
        resp = await super().handle_async_request(request)
        if len(self.read) - before > self.most:
            return httpx.Response(200, content=b" " * (MAX_ANSWER + 1), request=request)
        return resp


async def test_an_answer_too_large_is_asked_for_in_halves() -> None:
    names = ["Ромашка", "Анна Ли"]
    async with adapter(shop()) as crm:
        whole = await crm.find_deals_each(names)
    portal = Heavy(shop().tables)
    async with adapter(portal) as crm:
        assert await crm.find_deals_each(names) == whole
    assert max(len(hits) for hits in whole) == 2 and len(portal.asked) > 3
    portal.most = 0
    async with adapter(portal) as crm:
        with pytest.raises(CrmUnavailable) as err:
            await crm.find_deals("Ромашка")
    assert err.value.code == ANSWER_TOO_LARGE
