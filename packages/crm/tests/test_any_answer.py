"""Whatever a server its customer runs puts into an answer, a reading gives short texts and sane numbers or a
``CrmError``. The methods come from ``CRM``: a new one that reads fails here until it has its arguments."""

import contextlib
import copy
import dataclasses
import inspect
import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest

from alnuzum_crm.base import CRM, DESCRIPTION_LIMIT, ORDER_LIMIT, TEXT_LIMIT, cut, dec, ref
from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.errors import CrmError
from alnuzum_crm.http import RetryPolicy
from alnuzum_crm.odoo import Odoo
from alnuzum_crm.types import CompanyIn, ContactIn

#: what a reading is called with; the methods that write are named so that a new one is one or the other
READS: dict[str, dict[str, Any]] = {
    "account": {},
    "find_company": {"company": CompanyIn("Acme", inn="1234567890")},
    "find_companies": {
        "inn": "1234567890",
        "name": "Acme",
        "email": "a@example.com",
        "domain": "example.com",
    },
    "users": {},
    "find_contact": {"contact": ContactIn("Ann", email="a@example.com", phone="+998901234567")},
    "get_deal": {"deal_id": "7"},
    "list_products": {},
    "deal_history": {"company_id": "7"},
    "find_deals": {"query": "Acme"},
    "find_deals_each": {"queries": ["Acme", "Ann Lee"]},
    "stages": {},
    "purchases": {"company_id": "7"},
    "recent_purchases": {},
    "client_tasks": {"company_id": "7"},
    "client_names": {"ids": ["7"]},
}
WRITES = {
    "aclose", "create_company", "find_or_create_company", "link_contact", "create_contact",
    "find_or_create_contact", "create_product", "create_deal", "attach_file", "add_note", "add_task",
    "update_deal", "add_lines", "discard", "create_won_deal", "add_client_task", "discard_task",
}  # fmt: skip

HOSTILE: dict[str, Any] = {
    "a long text": "x" * 60_000,
    "spaces and a digit": " " * 60_000 + "5",
    "a number of a million digits": "1e999999",
    "the same as a number": 1e308,
    "not a number": "NaN",
    "infinity": float("inf"),
    "a list": [["x" * 60_000]],
    "null": None,
}
WHEN = "2026-12-01T10:00:00+03:00"
B24 = {
    "ID": "7", "TITLE": "Acme", "NAME": "Ann", "LAST_NAME": "Lee", "COMPANY_ID": "7", "CONTACT_ID": "8",
    "ENTITY_ID": "7", "RQ_INN": "1234567890", "OPPORTUNITY": "10.5", "CURRENCY_ID": "RUB", "STAGE_ID": "WON",
    "STAGE_SEMANTIC_ID": "S", "CLOSED": "Y", "CLOSEDATE": WHEN, "DATE_CREATE": WHEN, "DEADLINE": WHEN,
    "SUBJECT": "call", "DESCRIPTION": "text", "PRICE": 5, "QUANTITY": 2, "PRODUCT_ID": 9, "PRODUCT_NAME": "cable",
    "XML_ID": "A-1", "MEASURE": 5, "SECTION_ID": "3", "SYMBOL_RUS": "m", "STATUS_ID": "NEW", "SEMANTICS": "S",
    "EMAIL": [{"VALUE": "a@example.com"}], "PHONE": [{"VALUE": "+998901234567"}], "WEB": [{"VALUE": "example.com"}],
}  # fmt: skip
ODOO = {
    "id": 7, "name": "Acme", "vat": "1234567890", "phone": "+998901234567", "email": "a@example.com",
    "website": "example.com", "default_code": "A-1", "list_price": 5.0, "currency_id": [1, "UZS"],
    "uom_id": [1, "m"], "categ_id": [2, "Cables"], "description_sale": "text", "qty_available": 3.0,
    "expected_revenue": 10.5, "probability": 100, "active": True, "won_status": "won", "is_won": True,
    "create_date": "2026-12-01 10:00:00", "date_closed": "2026-12-01 10:00:00", "company_currency": [1, "UZS"],
    "stage_id": [4, "Won"], "partner_id": [7, "Acme"], "commercial_partner_id": [7, "Acme"], "is_company": True,
    "opportunity_id": [7, "deal"], "order_id": [7, "S1"], "product_id": [9, "cable"], "product_uom_qty": 2.0,
    "price_unit": 5.0, "display_type": False, "summary": "call", "date_deadline": "2026-12-01", "note": "text",
}  # fmt: skip


def bitrix24(row: dict[str, Any], result: Any = None) -> CRM:
    def one(method: str) -> Any:
        if result is not None:
            return result
        return {
            "crm.duplicate.findbycomm": {"COMPANY": [row["ID"]], "CONTACT": [row["ID"]]},
            "crm.deal.get": row,
            "crm.currency.base.get": row["CURRENCY_ID"],
            "crm.category.list": {"categories": [{"id": row["ID"], "name": row["NAME"]}]},
            "catalog.catalog.list": {"catalogs": [{"iblockId": row["ID"], "productIblockId": None}]},
            "catalog.product.list": {"products": [{"id": row["ID"], "quantity": row["QUANTITY"]}]},
        }.get(method, [row])

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1].removesuffix(".json")
        if method == "batch" and result is None:
            cmds = json.loads(request.content)["cmd"]
            found: Any = {"result": {k: one(c.split("?")[0]) for k, c in cmds.items()}}
        else:
            found = one(method)
        return httpx.Response(200, content=json.dumps({"result": found}))

    return Bitrix24("https://b24.example.com/rest/1/abcdef123456/", rate=10_000, retry=RetryPolicy(max_retries=0),
                    transport=httpx.MockTransport(handler))  # fmt: skip


def odoo(row: dict[str, Any], result: Any = None) -> CRM:
    def handler(request: httpx.Request) -> httpx.Response:
        args = json.loads(request.content)["params"]["args"]
        if len(args) < 5:
            found: Any = 7
        elif result is not None:
            found = result
        else:
            found = [row["id"]] if args[4] == "search" else [row]
        return httpx.Response(200, content=json.dumps({"jsonrpc": "2.0", "result": found}))

    return Odoo("https://odoo.example.com", "db", "user", "key", retry=RetryPolicy(max_retries=0), rate=10_000,
                transport=httpx.MockTransport(handler))  # fmt: skip


ADAPTERS: dict[str, tuple[Callable[..., CRM], dict[str, Any]]] = {
    "bitrix24": (bitrix24, B24),
    "odoo": (odoo, ODOO),
}


def leaves(value: Any, at: str = "") -> Iterator[tuple[str, Any]]:
    if dataclasses.is_dataclass(value):
        for f in dataclasses.fields(value):
            yield from leaves(getattr(value, f.name), f.name)
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from leaves(k, at)
            yield from leaves(v, at)
    elif isinstance(value, list | tuple | set | frozenset):
        for v in value:
            yield from leaves(v, at)
    else:
        yield at, value


def check(value: Any) -> int:
    n = 0
    for name, leaf in leaves(value):
        n += 1
        if isinstance(leaf, str):
            assert len(leaf) <= (DESCRIPTION_LIMIT if name == "description" else TEXT_LIMIT), name
        elif isinstance(leaf, Decimal):
            assert leaf.is_finite() and abs(leaf.adjusted()) <= ORDER_LIMIT, name
    return n


def test_every_method_of_an_adapter_is_a_reading_or_a_writing() -> None:
    names = {n for n, m in vars(CRM).items() if inspect.iscoroutinefunction(m) and not n.startswith("_")}
    assert names - set(READS) - WRITES == set() and set(READS) <= names


@pytest.mark.parametrize("method", READS)
@pytest.mark.parametrize("crm", ADAPTERS)
async def test_a_reading_of_any_answer(crm: str, method: str) -> None:
    make, row = ADAPTERS[crm]
    async with make(row) as adapter:
        assert check(await getattr(adapter, method)(**READS[method])) >= 1  # the lawful row is read
    broken: list[tuple[dict[str, Any], Any]] = [
        (row | {key: value}, None) for key in row for value in HOSTILE.values()
    ]
    nested = [k for k, v in row.items() if isinstance(v, list)]
    for key in nested:
        for value in HOSTILE.values():
            bad = copy.deepcopy(row)
            if isinstance(bad[key][0], dict):
                bad[key][0]["VALUE"] = value
                broken.append((bad, None))
            else:
                broken += [
                    (bad | {key: [value, bad[key][1]]}, None),
                    (bad | {key: [bad[key][0], value]}, None),
                ]
    whole: list[Any] = [*HOSTILE.values(), [None], [[]], {"result": 5}, [{}], {}, 5, "x"]
    broken += [(row, value) for value in whole]
    for hostile, result in broken:
        async with make(hostile, result) as adapter:
            with contextlib.suppress(CrmError):
                check(await getattr(adapter, method)(**READS[method]))


@pytest.mark.parametrize("crm", ADAPTERS)
async def test_a_row_without_an_id_does_not_take_the_page_with_it(crm: str) -> None:
    make, row = ADAPTERS[crm]
    key = "ID" if crm == "bitrix24" else "id"
    names = {"bitrix24": "NAME", "odoo": "name"}[crm]
    page = [row, row | {key: None}, row | {key: " " * 9000 + "5"}, row | {key: "8", names: "second"}]
    async with make(row, page) as adapter:
        assert [u.id for u in await adapter.users()] == ["7", "8"]


def test_the_three_entrances() -> None:
    assert (cut("x" * 9000), cut(None), cut(["x"]), cut(5), cut(0)) == ("x" * 500, "", "", "5", "0")
    assert [ref(v) for v in (7, "7", " 7 ", "007")] == ["7"] * 4
    assert {ref(v) for v in ("", None, True, 7.5, "7.5", "x", " " * 9000 + "5", "9" * 30, [7], "٧")} <= {
        None,
        "7",
    }
    assert [dec(v) for v in ("100.00000000", 2.5, "0", "-3")] == [Decimal(100), Decimal("2.5"), 0, -3]
    hostile = (
        "NaN",
        "Infinity",
        "1e999999",
        "0e999999",
        "1e31",
        "1e-999999",
        "9" * 65,
        "x",
        "",
        None,
        False,
        [1],
    )
    assert {dec(v) for v in hostile} == {None}
