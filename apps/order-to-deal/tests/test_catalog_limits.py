"""The catalog of a CRM its owner runs: what a hostile one may leave in memory and how long its texts take."""

import asyncio
import json
import random
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from weakref import WeakSet

import httpx
import pytest

from alnuzum_crm.base import host, norm_name, search_text
from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.errors import CrmUnavailable, CrmValidationError
from alnuzum_crm.types import CrmKind, Page, Product
from alnuzum_orders import catalog
from alnuzum_orders.catalog import MAX_ITEMS, Catalog, CatalogCache, item_of, parse_description, read_catalog
from alnuzum_orders.demo_catalog import DEMO_CATALOG
from alnuzum_orders.match import decide, rank
from alnuzum_orders.text import is_spec, norm, sku_key, tokens, unit_of

HOOK = "https://b24.example.com/rest/1/abcdef123456/"


def portal(row: Callable[[int], dict[str, Any]], asked: list[int]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("crm.product.list.json"):
            return httpx.Response(404, json={"error": "ERROR_METHOD_NOT_FOUND"})
        asked.append(1)
        start = len(asked) * 50
        rows = [row(start + i) for i in range(50)]
        return httpx.Response(200, json={"result": rows, "next": start})

    return httpx.MockTransport(handler)


async def test_long_texts_of_a_catalog_do_not_stay_and_long_articles_are_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catalog, "MAX_PAGES", 20)
    asked: list[int] = []

    def row(i: int) -> dict[str, Any]:
        return {"ID": str(i), "NAME": f"{i}" + "n" * 9000, "XML_ID": "x" * 30_000, "CURRENCY_ID": "c" * 9000,
                "PRICE": "1" * 9000, "DESCRIPTION": "Synonyms: " + "s" * 9000}  # fmt: skip

    async with Bitrix24(HOOK, transport=portal(row, asked), rate=100_000) as crm:
        found = await read_catalog(crm)
    kept = sum(len(repr(i)) for i in found.items)
    assert len(found.items) == 1000 and kept < 2_500_000  # of 57 million characters
    assert {i.sku for i in found.items} == {None} and {i.price for i in found.items} == {None}


async def test_a_catalog_ends_with_its_items_and_with_its_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []
    monkeypatch.setattr(catalog, "MAX_ITEMS", 120)
    lawful = portal(lambda i: {"ID": str(i), "NAME": f"Кабель {i}", "XML_ID": f"A-{i}"}, asked)
    async with Bitrix24(HOOK, transport=lawful, rate=100_000) as crm:
        found = await read_catalog(crm)
    assert len(found.items) == 120 and len(asked) == 3 and found.items[0].sku == "A-50"
    asked.clear()
    nameless = portal(lambda i: {"ID": str(i), "NAME": ""}, asked)
    async with Bitrix24(HOOK, transport=nameless, rate=100_000) as crm:
        assert (await read_catalog(crm)).items == ()
    assert len(asked) == catalog.MAX_PAGES == 2 * MAX_ITEMS // 50


def test_a_description_reads_as_before() -> None:
    about = parse_description(
        "Категория: Крепёж\n  Единица :уп\nPack: уп = 100 шт; кор=2,5 уп\nno colon\n: x\nPack:"
    )
    assert about == {"category": "Крепёж", "unit": "уп", "pack": "уп = 100 шт; кор=2,5 уп"}
    assert catalog._pack_specs("уп = 100 шт; кор=2,5 уп, паллета = 10 кор") == [
        ("уп", "100", "шт"),
        ("кор", "2,5", "уп"),
        ("паллета", "10", "кор"),
    ]
    assert catalog._pack_specs("уп=100шт кор=10 уп") == [("уп", "100", "шт"), ("кор", "10", "уп")]


HOSTILE: dict[str, tuple[Callable[[str], object], Callable[[int], str]]] = {
    "packs": (lambda t: catalog._pack_specs(t), lambda n: "a" * n),
    "packs with signs": (lambda t: catalog._pack_specs(t), lambda n: "a =1" * (n // 4)),
    "a line of spaces": (parse_description, lambda n: "Pack: x" + " " * n + "y"),
    "lines": (parse_description, lambda n: "a:\n" * (n // 3)),
    "norm, spaces after a digit": (norm, lambda n: "1" + " " * n + "z"),
    "norm, digits and spaces": (norm, lambda n: "1 " * (n // 2)),
    "norm, times": (norm, lambda n: "1x" * (n // 2)),
    "tokens": (tokens, lambda n: "a." * (n // 2)),
    "tokens of x": (tokens, lambda n: "x" * n),
    "sku": (sku_key, lambda n: "- " * (n // 2)),
    "unit": (unit_of, lambda n: "." * n),
    "name of a company": (norm_name, lambda n: '" ' * (n // 2)),
    "search": (search_text, lambda n: "ooo " * (n // 4)),
    "host": (host, lambda n: "a-" * (n // 2)),
}


@pytest.mark.parametrize("case", HOSTILE)
def test_a_text_twice_as_long_does_not_take_four_times_as_long(case: str) -> None:
    run, make = HOSTILE[case]

    def best(n: int) -> float:
        text = make(n)
        times = []
        for _ in range(3):
            started = time.perf_counter()
            run(text)
            times.append(time.perf_counter() - started)
        return min(times)

    short, long = best(20_000), best(160_000)  # eight times: linear is 8, quadratic 64
    assert long < 0.05 or long < 30 * short, (short, long)
    assert long < 2


def test_json_of_the_page_above_is_within_the_limit_of_one_answer() -> None:
    assert len(json.dumps("x" * 57_000)) * 50 < 4 * 2**20


# --- what a catalog weighs ---


def product(i: int, name: str, synonyms: list[str] | None = None, sku: str | None = None) -> Product:
    about = "Synonyms: " + ";".join(synonyms) if synonyms else None
    return Product(str(i), name, sku, Decimal(1), "KZT", None, None, about, None)


def made_of(products: list[Product]) -> Catalog:
    return Catalog(tuple(item_of(p) for p in products), "KZT", False)


def ordinary(n: int) -> list[Product]:
    kinds = ["Кабель ВВГнг(А)-LS", "Автоматический выключатель IEK", "Розетка двойная Schneider Glossa"]
    colours = ["белый", "чёрная", "серый", "бежевая", "красный"]
    return [
        product(
            i,
            f"{kinds[i % 3]} {i % 9}х{i % 7},5 {colours[i % 5]} бухта {i % 11}00 м",
            [f"{kinds[i % 3].split()[0]} {i % 9}x{i % 7}.5 {colours[(i + k) % 5]}" for k in range(4)],
            f"EL-{i:06}",
        )
        for i in range(n)
    ]


async def test_a_catalog_too_heavy_for_the_memory_is_refused_by_name_and_not_read_to_the_end() -> None:
    asked: list[int] = []
    heavy = portal(
        lambda i: {"ID": str(i), "NAME": "😀" * 490 + str(i), "XML_ID": "😀" * 480 + str(i),
                   "DESCRIPTION": "Synonyms: " + ";".join("😀" * 195 + f"{k:02}" for k in range(20))},
        asked,
    )  # fmt: skip
    async with Bitrix24(HOOK, transport=heavy, rate=100_000) as crm:
        with pytest.raises(CrmValidationError) as refused:
            await read_catalog(crm)
    assert refused.value.code == catalog.TOO_LARGE and "32 MiB" in str(refused.value)
    assert len(asked) < 40  # of a hundred pages


async def test_an_ordinary_catalog_of_five_thousand_products_is_read_and_kept() -> None:
    products = ordinary(MAX_ITEMS)
    rows = [
        {"ID": p.id, "NAME": p.name, "XML_ID": p.sku, "PRICE": "1", "CURRENCY_ID": "KZT",
         "DESCRIPTION": f"{p.description}\n{'A reliable product for a house and a factory. ' * 20}"}
        for p in products
    ]  # fmt: skip
    asked: list[int] = []
    async with Bitrix24(HOOK, transport=portal(lambda i: rows[i - 50], asked), rate=100_000) as crm:
        found = await read_catalog(crm)
    cache = CatalogCache()
    cache.put("own", found)
    assert len(found.items) == MAX_ITEMS and cache.get("own") is found
    assert found.index.weight < catalog.MAX_WEIGHT / 2


@pytest.fixture(autouse=True)
def nobody_elses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalogs and caches other probes left behind do not count in this one."""
    monkeypatch.setattr(catalog, "_ALIVE", WeakSet())
    monkeypatch.setattr(catalog, "_CACHES", WeakSet())


async def read(products: int) -> Catalog | str | None:
    """A catalog of so many products, or the code of its refusal (the error itself would hold the catalog)."""
    rows = [{"ID": p.id, "NAME": p.name, "XML_ID": p.sku} for p in ordinary(products)]

    def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("crm.product.list.json"):
            return httpx.Response(404, json={"error": "ERROR_METHOD_NOT_FOUND"})
        at = json.loads(request.content)["start"]
        more = {"next": at + 50} if at + 50 < products else {}
        return httpx.Response(200, json={"result": rows[at : at + 50], **more})

    async with Bitrix24(HOOK, transport=httpx.MockTransport(answer), rate=100_000) as crm:
        try:
            return await read_catalog(crm)
        except CrmValidationError as exc:
            return exc.code


async def alive(want: int) -> bool:
    """All catalogs together weigh ``want``, once the thread that read the last one has let go of it."""
    for _ in range(100):
        if catalog._alive() == want:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_catalog_weighs_as_long_as_somebody_holds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    in_work, cache = await read(100), CatalogCache()
    assert isinstance(in_work, Catalog)
    one = in_work.index.weight
    assert await alive(one)
    cache.put("own", in_work)
    assert await alive(one)  # the same one, not twice
    cache.drop("own")
    assert await alive(one)  # left the cache, an order still works with it
    del in_work
    assert await alive(0)
    monkeypatch.setattr(catalog, "MAX_WEIGHT", one // 2)
    assert await read(100) == "catalog_too_large" and await alive(0)


async def test_catalogs_together_meet_a_ceiling_the_large_first_and_the_small_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held: list[Any] = [await read(100)]
    one = held[0].index.weight
    monkeypatch.setattr(catalog, "FREE_WEIGHT", 2 * one)
    monkeypatch.setattr(catalog, "CROWDED_WEIGHT", 3 * one)
    monkeypatch.setattr(catalog, "MAX_ALIVE_WEIGHT", 5 * one + one // 2)
    held.append(await read(100))
    assert await read(250) == "catalog_busy" and await alive(2 * one)  # two and a half more
    held += [await read(100) for _ in range(3)]
    assert all(isinstance(x, Catalog) for x in held) and await alive(5 * one)
    assert await read(100) == "catalog_busy" and await alive(5 * one)
    cache = CatalogCache()
    for n in range(3):
        cache.put(str(n), held.pop())
    assert isinstance(await read(100), Catalog) and cache.get("0") is None  # the kept ones made room
    held.clear()
    assert await alive(0) and isinstance(await read(250), Catalog)


async def test_a_slow_crm_does_not_hold_its_catalog_longer_than_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Slow:
        kind = CrmKind.BITRIX24
        held = 0

        async def list_products(self, *, cursor: str | None = None, limit: int = 200) -> Page[Product]:
            if cursor:
                self.held = catalog._alive()
                await asyncio.sleep(3600)
            return Page(tuple(ordinary(50)), "50")

    monkeypatch.setattr(catalog, "READ_SECONDS", 0.3)
    crm: Any = Slow()

    async def refused() -> bool:
        try:
            await asyncio.wait_for(read_catalog(crm), 20)
        except CrmUnavailable:
            return True
        return False

    assert await refused() and crm.held > 0 and await alive(0)


def test_kept_catalogs_stay_within_their_weight_and_the_first_read_leaves_first() -> None:
    texts = ["😀" * 195 + f"{k:02}" for k in range(20)]
    large = made_of([product(i, f"{i}", texts) for i in range(1700)])
    small, tiny, cache = made_of(ordinary(200)), made_of(ordinary(3)), CatalogCache()
    assert catalog.MAX_KEPT_WEIGHT / 2 < large.index.weight < catalog.MAX_WEIGHT
    cache.put("small", small)
    cache.put("large", large)
    assert cache.get("small") is small and cache.get("large") is large
    cache.put("one more", large)
    assert cache.get("large") is None and cache.get("one more") is large
    # orders and voice keep one such cache each, in one process
    assert cache.weight <= catalog.MAX_KEPT_WEIGHT < 50 * 2**20
    for n in range(catalog.MAX_KEPT + 5):
        cache.put(f"{n}", tiny)
    assert cache.get("4") is None and cache.get("5") is tiny and len(cache._kept) == catalog.MAX_KEPT


def test_a_catalog_whose_time_is_over_does_not_stay_and_a_newer_reading_takes_its_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    small, cache = made_of(ordinary(3)), CatalogCache()
    cache.put("a", small)
    now[0] += 400
    cache.put("b", small)
    cache.put("a", newer := made_of(ordinary(2)))
    assert cache.get("a") is newer and cache.get("b") is small
    now[0] += 599
    assert cache.get("a") is newer
    now[0] += 1
    assert cache.get("a") is None
    cache.put("c", small)
    assert list(cache._kept) == ["c"]


# --- what matching costs and that it stayed the same ---


def plainly(text: str, found: Catalog) -> list[tuple[str, float]]:
    """The score as the header of match.py describes it, product by product, without the index."""

    def weigh(words: set[str]) -> float:
        return sum(2.5 if is_spec(w) else 1.0 for w in words)

    query, out = set(tokens(text)), []
    for item in found.items:
        names = [set(tokens(p)) for p in item.phrases]
        have = set().union(*names)
        if not query & have:
            continue
        best = max(2 * weigh(query & n) / (weigh(query) + weigh(n)) for n in names if n)
        score = 0.6 * best + 0.4 * (weigh(query & have) / weigh(query))
        if missing := [w for w in query - have if is_spec(w)]:
            score *= 0.55 ** min(len(missing), 3)
        out.append((round(score, 4), item))
    out.sort(key=lambda s: (-s[0], s[1].name))
    return [(item.id, score) for score, item in out if score > 0]


WORDS = [
    "кабель", "Провод", "автомат", "розетка", "белая", "белый", "чёрный", "Glossa", "глосса", "ввг", "для", "шт",
    "3x2,5", "3х2.5", "C16", "с16", "16А", "10 Вт", "10w", "5 мм", "1/2", "IP-44", "\"нг\"", "--", "ﷺ", "½",
]  # fmt: skip


def test_the_ranking_is_the_plain_formula_to_the_last_digit() -> None:
    r = random.Random(7)

    def some(most: int) -> str:
        return " ".join(r.choice(WORDS) for _ in range(r.randint(1, most)))

    demo = [
        Product(f"p{n}", i.name, i.sku, i.price_rub, "RUB", i.unit, i.category, i.description(), None)
        for n, i in enumerate(DEMO_CATALOG, 1)
    ]
    made = [
        [product(i, some(7), [some(5) for _ in range(r.choice([0, 1, 4, 20]))]) for i in range(40)]
        for _ in range(5)
    ]
    for products in (demo, ordinary(60), *made):
        found = made_of(products)
        lines = [some(8) for _ in range(12)] + [p.name[: r.randint(4, 60)] for p in products[:12]]
        for line in lines:
            assert [(s.item.id, s.score) for s in rank(line, found, limit=10**6)] == plainly(line, found), (
                line
            )


def test_a_name_or_an_article_of_two_products_and_one_of_one() -> None:
    found = made_of([
        product(1, "Кабель «NYM» 3х2,5", ["провод"], "АС-100"),
        product(2, "Кабель", ["Провод", "ПРОВОД", "шнур", "Шнур"], "EL 200"),
        product(3, "Лампа", None, "EL-200"),
    ])  # fmt: skip
    assert decide("кабель nym 3x2.5", None, "", found).item is found.items[0]
    assert decide("ШНУР", None, "", found).item is found.items[1]  # twice, but of one product
    assert decide("провод", None, "", found).item is None  # of two products
    assert decide("что-то", "ас 100", "", found).item is found.items[0]
    assert decide("что-то", None, "нужна el200 5 шт", found).item is found.items[2]  # the last of two


def test_the_longest_line_over_a_catalog_of_words_is_quick() -> None:
    sizes = [str(n) for n in range(10, 76)]  # 66 sizes, 197 characters: what a line and a synonym can hold
    names = [" ".join(sizes[k:] + sizes[:k]) for k in range(20)]
    found = made_of([product(i, " ".join(sizes), names) for i in range(300)])
    assert sum(len(having) for having in found.index.words.values()) == 300 * catalog.MAX_WORDS
    started = time.perf_counter()
    verdict = decide(" ".join(reversed(sizes)), None, "", found)
    assert time.perf_counter() - started < 1  # it took minutes when every line cut every name into words
    assert verdict.candidates[0].score == 1.0


def test_words_above_the_limit_of_a_product_only_lower_its_score() -> None:
    long = [f"w{k}a{j}" for k in range(20) for j in range(30)]
    synonyms = [" ".join(long[k * 30 : k * 30 + 30]) for k in range(20)]
    found = made_of([product(1, "Кабель", synonyms), product(2, "Провод медный")])
    first, last = " ".join(long[:20]), " ".join(long[-20:])
    assert rank(first, found)[0].score == dict(plainly(first, found))["1"]
    assert rank(last, found) == []
    assert decide(synonyms[-1], None, "", found).item is found.items[0]  # the whole name still finds it
