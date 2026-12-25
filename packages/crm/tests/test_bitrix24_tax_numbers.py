"""The BIN and the IIN of Kazakhstan in Bitrix24. NOT checked live: every answer here is made from the pages of
github.com/bitrix-tools/b24-rest-docs (25.12.2026), named beside it, and what the pages do not say must end as
it did before the BIN was known: the company found by RQ_INN, made, its number in RQ_INN."""

import json
import re
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.errors import CrmRateLimited
from alnuzum_crm.http import RetryPolicy
from alnuzum_crm.types import CompanyIn

BIN = "050140005434"
# _includes/system-errors.md: QUERY_LIMIT_EXCEEDED, INTERNAL_SERVER_ERROR
BUSY = {"error": "QUERY_LIMIT_EXCEEDED", "error_description": "Too many requests"}
BROKEN = {"error": "INTERNAL_SERVER_ERROR", "error_description": "Internal server error"}
# presets/crm-requisite-preset-list.md: how a CRM list answers about a field it does not know
UNKNOWN = {"error": "100", "error_description": "Unknown field definition `RQ_BIN` (RQ_BIN)"}


class Portal:
    """A portal: ``companies`` id -> title, ``requisites`` rows, ``fields`` of its preset."""

    def __init__(self, fields: Any = ("RQ_COMPANY_NAME", "RQ_BIN"), requisites: Any = ()) -> None:
        self.fields = fields
        self.requisites = [dict(r) for r in requisites]
        self.companies = {str(r["ENTITY_ID"]): "ТОО Ромашка" for r in self.requisites}
        self.refuses: dict[str, dict[str, str]] = {}  # a tax field -> the error of a method that names it
        self.busy_times: int | None = None  # how many batches ``refuses`` lasts; None: for ever
        self.batches: list[list[str]] = []
        self.passes_over: set[str] = set()  # tax fields whose filter it ignores without an error
        self.posts: list[str] = []
        self.added: list[dict[str, Any]] = []

    def error(self, fields: Any) -> dict[str, str] | None:
        return next((e for name, e in self.refuses.items() if name in fields), None)

    def one(self, method: str, p: dict[str, Any]) -> tuple[Any, dict[str, str] | None]:
        if method == "crm.requisite.list":
            # universal/crm-requisite-list.md: rows with the fields of ``select``; "=" is the default filter
            flt, select = p["filter"], p["select"]
            if error := self.error([*flt, *select]):
                return None, error
            ids = {str(i) for i in flt.get("ENTITY_ID", [])}
            tax = {k: v for k, v in flt.items() if k.startswith("RQ_") and k not in self.passes_over}
            return [
                {k: r.get(k) for k in select}
                for r in self.requisites
                if (not ids or str(r["ENTITY_ID"]) in ids) and all(r.get(k) == v for k, v in tax.items())
            ][:50], None
        if method == "crm.company.list":
            return [{"ID": i, "TITLE": t} for i, t in self.companies.items()], None
        if method == "crm.requisite.preset.list":  # presets/crm-requisite-preset-list.md
            return [{"ID": "1", "ENTITY_TYPE_ID": "8", "XML_ID": ""}], None
        if method == "crm.requisite.preset.field.list":  # presets/fields/crm-requisite-preset-field-list.md
            assert p == {"preset": {"ID": 1}}
            if isinstance(self.fields, dict):
                return None, self.fields
            return [{"ID": n, "FIELD_NAME": f, "SORT": 500} for n, f in enumerate(self.fields)], None
        if method == "crm.requisite.add":  # universal/crm-requisite-add.md: the new id
            if error := self.error(p["fields"]):
                return None, error
            self.added.append(p["fields"])
            return 40, None
        if method == "crm.duplicate.findbycomm":  # duplicates/crm-duplicate-find-by-comm.md
            return {"COMPANY": [9]}, None
        assert method == "crm.company.add", method
        return 61, None

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
        params = json.loads(request.content or b"{}")
        self.posts.append(method)
        if method != "batch":
            result, error = self.one(method, params)
            return httpx.Response(400, json=error) if error else httpx.Response(200, json={"result": result})
        # settings/how-to-call-rest-api/batch.md: with halt 0 a failure goes to result_error under its key
        done, errors = {}, {}
        self.batches.append(list(params["cmd"]))
        if self.busy_times is not None:
            self.busy_times -= 1
            if self.busy_times < 0:
                self.refuses = {}
        for key, cmd in params["cmd"].items():
            name, _, query = cmd.partition("?")
            nested: dict[str, Any] = {}
            for path, value in parse_qsl(query):
                first, *rest = re.findall(r"[^\[\]]+", path)
                if not rest:
                    nested[first] = value
                    continue
                second, *third = rest
                if third or first in ("select", "values"):
                    node = nested.setdefault(first, {}) if third else nested
                    node.setdefault(second if third else first, []).append(value)
                else:
                    nested.setdefault(first, {})[second] = value
            result, error = self.one(name, nested)
            if error:
                errors[key] = error
            else:
                done[key] = result
        return httpx.Response(200, json={"result": {"result": done or [], "result_error": errors or []}})

    def crm(self, retries: int = 0) -> Bitrix24:
        return Bitrix24(
            "https://acme.bitrix24.kz/rest/1/abcdef123456/",
            rate=1000,
            retry=RetryPolicy(max_retries=retries, backoff=0.0),
            transport=httpx.MockTransport(self.handler),
        )

    def numbers(self) -> list[dict[str, str]]:
        return [{k: v for k, v in row.items() if k.startswith("RQ_")} for row in self.added]


@pytest.mark.parametrize("field", ["RQ_INN", "RQ_BIN", "RQ_IIN"])
async def test_a_company_is_found_by_the_number_in_any_tax_field(field: str) -> None:
    portal = Portal(requisites=[{"ENTITY_ID": "7", field: BIN}])
    async with portal.crm() as crm:
        assert await crm.find_company(CompanyIn("Другое имя", inn=BIN)) == "7"
        assert portal.posts == ["batch"]  # as many requests as the search by RQ_INN alone took
        (hit,) = await crm.find_companies(inn=BIN)
        assert (hit.id, hit.inn) == ("7", BIN)
        assert portal.posts == ["batch"] * 3


@pytest.mark.parametrize("field", ["RQ_BIN", "RQ_IIN"])
async def test_a_namesake_with_another_bin_is_another_company(field: str) -> None:
    portal = Portal(requisites=[{"ENTITY_ID": "7", field: "990140000001"}])
    async with portal.crm() as crm:
        assert await crm.find_company(CompanyIn("ТОО Ромашка", inn=BIN)) is None
        portal.requisites[0][field] = ""
        assert await crm.find_company(CompanyIn("ТОО Ромашка", inn=BIN)) == "7"


async def test_of_several_numbers_the_hit_shows_the_one_asked_for() -> None:
    rows = [
        {"ENTITY_ID": "7", "RQ_INN": "7702222222", "RQ_BIN": BIN},
        {"ENTITY_ID": "7", "RQ_INN": "7703333333"},
    ]
    async with Portal(requisites=rows).crm() as crm:
        for asked in (BIN, "7702222222", "7703333333"):
            (hit,) = await crm.find_companies(inn=asked)
            assert hit.inn == asked


@pytest.mark.parametrize(
    ("fields", "number", "field"),
    [
        (("RQ_COMPANY_NAME", "RQ_BIN"), BIN, "RQ_BIN"),
        (("RQ_INN", "RQ_BIN", "RQ_IIN"), BIN, "RQ_BIN"),
        (("RQ_FIRST_NAME", "RQ_IIN"), BIN, "RQ_IIN"),
        # 12 digits are an INN of a Russian sole proprietor too: the preset tells, not the length
        (("RQ_INN", "RQ_OGRNIP"), "500100732259", "RQ_INN"),
        # a foreign company on a Kazakh portal: the field its card shows, unless the INN is there too
        (("RQ_BIN",), "7717586110", "RQ_BIN"),
        (("RQ_INN", "RQ_BIN"), "7717586110", "RQ_INN"),
        # crm/field-length-limits.md: RQ_BIN holds 12 characters, RQ_INN 15
        (("RQ_BIN",), "31119061400012", "RQ_INN"),
        # none of ours in the preset
        (("RQ_COMPANY_NAME", "RQ_VAT_ID"), BIN, "RQ_INN"),
    ],
)
async def test_the_number_goes_to_the_field_of_the_preset(
    fields: tuple[str, ...], number: str, field: str
) -> None:
    portal = Portal(fields=fields)
    async with portal.crm() as crm:
        await crm.create_company(CompanyIn("ТОО Ромашка", inn=number))
        await crm.create_company(CompanyIn("ТОО Лютик", inn=number))
    assert portal.numbers() == [{field: number}] * 2
    # one request more, once: the fields of the preset are kept
    assert portal.posts.count("crm.requisite.preset.field.list") == 1


async def test_a_preset_with_deleted_fields_answers_with_an_object(monkeypatch: pytest.MonkeyPatch) -> None:
    # the page of the method: "Если из шаблона удаляли поля, приходит объект с числовыми ключами"
    portal = Portal()
    real = portal.one
    rows = {"0": {"ID": 1, "FIELD_NAME": "RQ_COMPANY_NAME"}, "2": {"ID": 3, "FIELD_NAME": "RQ_BIN"}}
    monkeypatch.setattr(portal, "one", lambda m, p: (rows, None) if m.endswith("field.list") else real(m, p))
    async with portal.crm() as crm:
        await crm.create_company(CompanyIn("ТОО Ромашка", inn=BIN))
    assert portal.numbers() == [{"RQ_BIN": BIN}]


# --- a portal that does not do as documented: as before the BIN ---


@pytest.mark.parametrize(
    "answer",
    [
        # the errors of the method's page and of _includes/system-errors.md
        {"error": "", "error_description": "Access denied."},
        {"error": "", "error_description": "The Preset with ID '1' is not found"},
        {"error": "ERROR_METHOD_NOT_FOUND", "error_description": "Method not found!"},
        BUSY,
        BROKEN,
    ],
)
async def test_without_the_list_of_fields_the_company_is_made_with_rq_inn(answer: dict[str, str]) -> None:
    portal = Portal(fields=answer)
    async with portal.crm() as crm:
        assert await crm.create_company(CompanyIn("ТОО Ромашка", inn=BIN)) == "61"
    assert portal.numbers() == [{"RQ_INN": BIN}]


@pytest.mark.parametrize("junk", [None, True, "RQ_BIN", [], [None, "RQ_BIN"], {}])
async def test_a_list_of_fields_of_another_shape_is_no_list(
    monkeypatch: pytest.MonkeyPatch, junk: Any
) -> None:
    portal = Portal()
    real = portal.one
    monkeypatch.setattr(portal, "one", lambda m, p: (junk, None) if m.endswith("field.list") else real(m, p))
    async with portal.crm() as crm:
        assert await crm.create_company(CompanyIn("ТОО Ромашка", inn=BIN)) == "61"
    assert portal.numbers() == [{"RQ_INN": BIN}]


async def test_a_requisite_refused_with_the_bin_is_written_with_the_inn() -> None:
    portal = Portal()
    portal.refuses = {"RQ_BIN": UNKNOWN}
    async with portal.crm() as crm:
        assert await crm.create_company(CompanyIn("ТОО Ромашка", inn=BIN)) == "61"
    assert portal.numbers() == [{"RQ_INN": BIN}]


async def test_a_refused_second_field_does_not_break_the_search_by_the_first() -> None:
    portal = Portal(
        requisites=[{"ENTITY_ID": "7", "RQ_INN": BIN}, {"ENTITY_ID": "8", "RQ_INN": "990140000001"}]
    )
    portal.refuses = {"RQ_BIN": UNKNOWN, "RQ_IIN": UNKNOWN}
    async with portal.crm() as crm:
        assert await crm.find_company(CompanyIn("Другое имя", inn=BIN)) == "7"
        (hit,) = await crm.find_companies(inn=BIN)
        assert (hit.id, hit.inn) == ("7", BIN)
        # nothing by the number: the namesakes are compared by RQ_INN alone, with no request that would fail
        portal.companies = {"8": "ТОО Ромашка"}
        portal.posts.clear()
        assert await crm.find_company(CompanyIn("ТОО Ромашка", inn="050140009999")) is None
        assert portal.posts == ["batch", "crm.company.list", "crm.requisite.list"]


@pytest.mark.parametrize("ignored", [{"RQ_BIN", "RQ_IIN"}, {"RQ_INN"}, {"RQ_INN", "RQ_BIN", "RQ_IIN"}])
async def test_a_filter_passed_over_in_silence_finds_no_stranger(ignored: set[str]) -> None:
    """The portal ignores %WEB, %EMAIL and %PHONE without an error (live, 09.11) and gives its first rows. If it
    does so with a tax field, those companies hold other numbers, or none."""
    strangers = [
        {"ENTITY_ID": "3", "RQ_INN": "7702222222"},
        {"ENTITY_ID": "4", "RQ_BIN": "990140000001"},
        {"ENTITY_ID": "5", "RQ_IIN": "880140000002"},
        {"ENTITY_ID": "6"},
    ]
    portal = Portal(requisites=[*strangers, {"ENTITY_ID": "8", "RQ_BIN": BIN}])
    portal.passes_over = ignored
    async with portal.crm() as crm:
        assert await crm.find_company(CompanyIn("Другое имя", inn=BIN)) == "8"
        assert [h.id for h in await crm.find_companies(inn=BIN)] == ["8"]
        portal.requisites.pop()
        assert await crm.find_companies(inn=BIN) == []
        ref = await crm.find_or_create_company(CompanyIn("Другое имя", inn=BIN))
        assert (ref.id, ref.created) == ("61", True)
        # the right one is behind the first page: not found by this field, and still no stranger
        portal.requisites = [{"ENTITY_ID": str(n), "RQ_INN": f"77{n:08}"} for n in range(100, 160)]
        portal.requisites.append({"ENTITY_ID": "8", "RQ_BIN": BIN})
        seen = None if "RQ_BIN" in ignored else "8"
        assert await crm.find_company(CompanyIn("Другое имя", inn=BIN)) == seen


async def test_fields_refused_only_when_read_are_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    portal = Portal(requisites=[{"ENTITY_ID": "8", "RQ_INN": "990140000001"}])
    real = portal.one

    def one(method: str, p: dict[str, Any]) -> tuple[Any, dict[str, str] | None]:
        return (None, UNKNOWN) if "RQ_BIN" in p.get("select", ()) else real(method, p)

    monkeypatch.setattr(portal, "one", one)
    async with portal.crm() as crm:
        assert await crm.find_company(CompanyIn("ТОО Ромашка", inn=BIN)) is None
        assert (await crm.find_companies(inn="990140000001"))[0].inn == "990140000001"


@pytest.mark.parametrize("answer", [BUSY, BROKEN])
async def test_a_busy_portal_is_not_a_refusal(answer: dict[str, str]) -> None:
    """The second field did not answer now: what RQ_INN found stands, and when it found nothing nobody may say
    the company is not there, or a second one would be made."""
    portal = Portal(requisites=[{"ENTITY_ID": "7", "RQ_INN": BIN}])
    portal.refuses = {"RQ_BIN": answer}
    async with portal.crm() as crm:
        assert await crm.find_company(CompanyIn("ТОО Ромашка", inn=BIN)) == "7"
        portal.requisites[0] = {"ENTITY_ID": "7", "RQ_BIN": BIN}
        for search in (crm.find_company(CompanyIn("Другое", inn=BIN)), crm.find_companies(inn=BIN)):
            with pytest.raises(Exception, match="requisite") as caught:
                await search
            assert isinstance(caught.value, CrmRateLimited) == (answer is BUSY)


@pytest.mark.parametrize("answer", [BUSY, BROKEN])
@pytest.mark.parametrize("known", [True, False])
async def test_a_field_the_portal_was_busy_for_is_asked_again(answer: dict[str, str], known: bool) -> None:
    """The answer to a batch is 200 even when one of its searches met the limit: before the BIN the company was
    simply found or made, and it still is."""
    portal = Portal(requisites=[{"ENTITY_ID": "7", "RQ_BIN": BIN}] if known else [])
    portal.refuses, portal.busy_times = {"RQ_BIN": answer}, 2
    async with portal.crm(retries=4) as crm:
        ref = await crm.find_or_create_company(CompanyIn("Другое имя", inn=BIN))
    assert (ref.id, ref.created) == (("7", False) if known else ("61", True))
    assert portal.batches == [["inn", "bin", "iin"], ["bin"], ["bin"]]  # only what had no answer


async def test_a_field_busy_for_good_makes_no_second_company() -> None:
    portal = Portal()
    portal.refuses = {"RQ_BIN": BUSY}
    async with portal.crm(retries=4) as crm:
        with pytest.raises(CrmRateLimited):
            await crm.find_or_create_company(CompanyIn("Другое имя", inn=BIN))
    assert portal.batches == [["inn", "bin", "iin"], ["bin"], ["bin"]]
    assert "crm.company.add" not in portal.posts


@pytest.mark.parametrize("lost", [False, True])
async def test_a_busy_tax_field_does_not_hide_what_another_key_found(
    monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    portal = Portal(requisites=[{"ENTITY_ID": "9", "RQ_INN": "7702222222"}])
    portal.refuses = {"RQ_BIN": BUSY}
    real = portal.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if lost and list(json.loads(request.content).get("cmd", ())) == ["bin"]:
            raise httpx.ConnectTimeout("the repeat did not come through")
        return real(request)

    monkeypatch.setattr(portal, "handler", handler)
    async with portal.crm(retries=2) as crm:
        (hit,) = await crm.find_companies(inn=BIN, email="info@romashka.kz")
    assert (hit.id, hit.inn) == ("9", "7702222222")
