"""The catalog of a CRM its owner runs: what a hostile one may leave in memory and how long its texts take."""

import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from alnuzum_crm.base import host, norm_name, search_text
from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_orders import catalog
from alnuzum_orders.catalog import MAX_ITEMS, parse_description, read_catalog
from alnuzum_orders.text import norm, sku_key, tokens, unit_of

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
