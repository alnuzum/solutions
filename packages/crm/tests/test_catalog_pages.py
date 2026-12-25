"""The catalog of a Bitrix24 portal: 200 products asked for at once are four pages in one batch and their stock
in another; what is read is what page after page gave."""

from typing import Any

import httpx
import pytest

from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.errors import CrmAuthError
from alnuzum_crm.http import MAX_ANSWER, RetryPolicy
from alnuzum_crm.testing import NO_METHOD, MemoryPortal
from alnuzum_crm.types import Product

HOOK = "https://example.bitrix24.ru/rest/1/WEBHOOKTOKEN/"


def tables(products: int) -> dict[str, list[dict[str, Any]]]:
    goods: list[dict[str, Any]] = [
        {
            "ID": str(3 * n),
            "NAME": f"Кабель {n}",
            "PRICE": f"{n}.50",
            "CURRENCY_ID": "RUB",
            "XML_ID": f"A-{n}",
            "MEASURE": "9",
            "SECTION_ID": "3" if n % 2 else None,
            "DESCRIPTION": f"Синонимы: {n}",
        }
        for n in range(1, products + 1)
    ]
    return {
        "crm.product.list": goods,
        "catalog.product.list": [
            {"id": int(g["ID"]), "iblockId": 14, "quantity": n} for n, g in enumerate(goods) if n % 5
        ],
        "catalog.catalog.list": [{"iblockId": 14, "productIblockId": None}],
        "crm.measure.list": [{"ID": "9", "SYMBOL_RUS": "м"}],
        "crm.productsection.list": [{"ID": "3", "NAME": "Электрика"}],
    }


def adapter(portal: httpx.AsyncBaseTransport) -> Bitrix24:
    return Bitrix24(HOOK, rate=100_000, retry=RetryPolicy(max_retries=0), transport=portal)


async def whole(portal: httpx.AsyncBaseTransport, limit: int) -> list[Product]:
    out: list[Product] = []
    async with adapter(portal) as crm:
        cursor: str | None = None
        for _ in range(100):
            page = await crm.list_products(cursor=cursor, limit=limit)
            assert len(page.items) <= limit
            out += page.items
            cursor = page.next_cursor
            if cursor is None:
                return out
    raise AssertionError("the catalog has no end")


@pytest.mark.parametrize("products", [0, 1, 50, 51, 199, 200, 201, 430])
async def test_pages_in_a_batch_give_what_page_after_page_gave(products: int) -> None:
    portal = MemoryPortal(tables(products))
    single = await whole(portal, 50)
    assert len(single) == products and set(portal.asked) & {"batch"} == set()
    alone = len(portal.asked)
    assert await whole(portal, 200) == single
    assert await whole(portal, 130) == single  # two pages of the three asked for
    portal.asked.clear()
    await whole(portal, 200)
    # the names of units, of sections, the catalog; for every 200 products a request and one for their stock
    assert len(portal.asked) <= 3 + 2 * max(1, -(-products // 200))
    if products == 430:
        assert (alone, len(portal.asked)) == (3 + 2 * 9, 3 + 2 * 3)


class LastPageAgain(MemoryPortal):
    """A portal that answers a start beyond the end with its last page."""

    def _page(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        last = max(0, len(self.tables[method]) - 1) // 50 * 50
        return super()._page(method, params | {"start": min(int(params.get("start") or 0), last)})


async def test_a_page_nobody_named_as_the_next_does_not_count() -> None:
    found = await whole(LastPageAgain(tables(60)), 200)
    assert [p.name for p in found] == [f"Кабель {n}" for n in range(1, 61)]


class Heavy(MemoryPortal):
    """A portal whose answer is over the limit when it holds products of more than one page."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        before = len(self.read)
        resp = await super().handle_async_request(request)
        if sum(method == "crm.product.list" for method, _ in self.read[before:]) > 1:
            return httpx.Response(200, content=b" " * (MAX_ANSWER + 1), request=request)
        return resp


async def test_products_too_large_for_one_answer_come_in_fewer_pages_at_once() -> None:
    portal = Heavy(tables(430))
    assert await whole(portal, 200) == await whole(MemoryPortal(tables(430)), 50)


class VeryHeavy(MemoryPortal):
    """A portal where even one page of products is over the limit while it has the long texts."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        before = len(self.read)
        resp = await super().handle_async_request(request)
        if any(m == "crm.product.list" and "DESCRIPTION" in p["select"] for m, p in self.read[before:]):
            return httpx.Response(200, content=b" " * (MAX_ANSWER + 1), request=request)
        return resp


async def test_products_with_texts_too_long_come_without_them_a_page_at_a_time() -> None:
    portal = VeryHeavy(tables(120))
    found = await whole(portal, 200)
    assert len(found) == 120 and {p.description for p in found} == {None}
    assert portal.asked.count("batch") == 3  # four pages, two, one: then it is known


async def test_many_products_without_the_method_of_their_stock() -> None:
    portal = MemoryPortal(tables(120))
    portal.fails = lambda method, _params: (404, NO_METHOD) if method == "catalog.product.list" else None
    async with adapter(portal) as crm:
        page = await crm.list_products(limit=200)
        assert len(page.items) == 120 and {p.stock for p in page.items} == {None}
        assert crm.stock_denied and crm.stock_lacked


async def test_a_refused_key_is_said_at_once() -> None:
    portal = MemoryPortal(tables(1))
    portal.fails = lambda _method, _params: (401, {"error": "INVALID_CREDENTIALS"})
    async with adapter(portal) as crm:
        with pytest.raises(CrmAuthError):
            await crm.list_products(limit=200)
    assert portal.asked == ["batch"]
