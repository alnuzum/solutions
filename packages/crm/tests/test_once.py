"""A record is made once: the CRM ran the request and its answer was lost, so the adapter finds the record
instead of making a second one. Each CRM here is a small server that keeps what it is given."""

import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from typing import Any, ClassVar

import httpx
import pytest

from alnuzum_crm import amocrm, http
from alnuzum_crm.amocrm import AmoCRM
from alnuzum_crm.base import CRM, same_due, same_text
from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.errors import CrmError, CrmUnavailable
from alnuzum_crm.http import HttpCore, RateLimiter, RetryPolicy
from alnuzum_crm.odoo import Odoo
from alnuzum_crm.testing import LostAnswer, MemoryPortal, operation
from alnuzum_crm.tokens import StaticToken
from alnuzum_crm.types import CompanyIn, ContactIn, DealIn, DealLine, FileIn, ProductIn, TaskIn
from alnuzum_crm.zoho import ZohoCRM

from .odoo_fake import FakeOdoo

FAST = RetryPolicy(max_retries=3, backoff=0.001)
NOW = datetime.now(UTC)
TASK = TaskIn("Call the client", NOW + timedelta(days=1))
CONTACT = ContactIn("Anna", email="Anna@example.com", phone="+998 00 123 45 67")
COMPANY = CompanyIn("Acme", inn="301234567")
LINE = DealLine("Cable", Decimal(3), Decimal("10.25"), product_id="7")
NEW_LINE = DealLine("Work", Decimal(1), Decimal(50))


@pytest.fixture(autouse=True)
def no_recount(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(amocrm, "RECOUNT_WAIT", 0.0)


def stamp() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


class Portal(MemoryPortal):
    """Bitrix24."""

    ADDS: ClassVar[dict[str, str]] = {
        "crm.company.add": "crm.company.list",
        "crm.contact.add": "crm.contact.list",
        "crm.deal.add": "crm.deal.list",
        "crm.product.add": "crm.product.list",
        "crm.requisite.add": "crm.requisite.list",
        "crm.productsection.add": "crm.productsection.list",
        "crm.timeline.comment.add": "crm.timeline.comment.list",
    }

    def __init__(self) -> None:
        super().__init__({name: [] for name in (*self.ADDS.values(), "crm.activity.list")})
        self.tables["crm.requisite.preset.list"] = [{"ID": "1"}]
        self.tables["crm.requisite.preset.field.list"] = [{"ID": "1", "FIELD_NAME": "RQ_INN"}]
        self.tables["catalog.catalog.list"] = [{"iblockId": 25, "productIblockId": None}]
        self.rows: list[dict[str, Any]] = []  # products of deals
        self.bound: list[dict[str, Any]] = []
        self.made = 100

    def _page(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        params.get("filter", {}).pop("EMAIL", None)  # a filter passed over: the adapter compares again
        return super()._page(method, params)

    def _answer(self, method: str, params: dict[str, Any]) -> Any:
        fields = params.get("fields", params)
        self.made += 1
        row = {"ID": str(self.made), "DATE_CREATE": stamp().isoformat(), "CREATED": stamp().isoformat()}
        if table := self.ADDS.get(method):
            self.tables[table].append(row | fields)
            return {"result": self.made}
        if method == "crm.activity.todo.add":
            names = {"ownerTypeId": "OWNER_TYPE_ID", "ownerId": "OWNER_ID", "title": "SUBJECT"}
            names |= {"description": "DESCRIPTION", "deadline": "DEADLINE"}
            self.tables["crm.activity.list"].append(row | {names[k]: v for k, v in fields.items()})
            return {"result": {"id": self.made}}
        if method == "crm.item.productrow.add":
            self.rows.append(
                {"PRODUCT_ID": fields["productId"], "PRICE": fields["price"], "QUANTITY": fields["quantity"]}
            )
            return {"result": {"productRow": {"id": self.made}}}
        if method == "crm.deal.productrows.set":
            self.rows = params["rows"]
            return {"result": True}
        if method == "crm.deal.productrows.get":
            return {"result": self.rows}
        if method == "crm.contact.company.add":
            self.bound.append(fields)
            return {"result": True}
        if method == "crm.contact.company.items.get":
            return {"result": self.bound}
        if method == "crm.currency.base.get":
            return {"result": "RUB"}
        return super()._answer(method, params)


class Amo(httpx.AsyncBaseTransport):
    """amoCRM: the newest first, a related list by the address."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.links: list[Any] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v4/")
        key = path.rsplit("/", 1)[-1]
        if path == "account":
            return self._json({"currency": "RUB", "drive_url": "https://drive-b.amocrm.ru"})
        if path == "catalogs":
            return self._json({"_embedded": {"catalogs": [{"id": 5, "type": "products"}]}})
        if key == "custom_fields":
            code = "PRICE" if "catalogs" in path else "INN"
            return self._json({"_embedded": {"custom_fields": [{"id": 9, "code": code}]}})
        if key == "link":
            self.links.append(json.loads(request.content))
            return self._json({})
        table = self.tables.setdefault(key, [])
        if request.method == "POST":
            made = []
            for item in json.loads(request.content):
                row = item | {"id": 100 + sum(map(len, self.tables.values()))}
                row["created_at"] = int(stamp().timestamp())
                for field in row.get("custom_fields_values") or []:
                    if field.get("field_id") == 9:
                        field["field_code"] = "PRICE" if key == "elements" else "INN"
                table.append(row)
                made.append({"id": row["id"]})
            return self._json({"_embedded": {key: made}})
        if not table:
            return httpx.Response(204)
        return self._json({"_embedded": {key: table[::-1]}})

    @staticmethod
    def _json(data: Any) -> httpx.Response:
        return httpx.Response(200, json=data)


class Zoho(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/crm/v8/").split("/")
        if path[0] == "settings":
            stage = {"api_name": "Stage", "pick_list_values": [{"actual_value": "New"}]}
            inn = {"api_name": "INN", "field_label": "INN", "custom_field": True}
            return httpx.Response(200, json={"fields": [stage, inn]})
        table = self.tables.setdefault(path[-1] if not path[-1].isdigit() else path[-2], [])
        if request.method == "POST":
            sent = (
                {"File_Name": "a.txt"}
                if path[-1] == "Attachments"
                else json.loads(request.content)["data"][0]
            )
            row = sent | {"id": str(100 + len(table)), "Created_Time": stamp().isoformat()}
            table.append(row)
            return httpx.Response(201, json={"data": [{"status": "success", "details": {"id": row["id"]}}]})
        rows = [r for r in table if r["id"] == path[-1]] if path[-1].isdigit() else table[::-1]
        return httpx.Response(200, json={"data": rows}) if rows else httpx.Response(204)


class OdooServer(FakeOdoo):
    def __init__(self) -> None:
        super().__init__({"ir.model": [{"id": 1, "model": "crm.lead"}, {"id": 2, "model": "res.partner"}]})
        self.records["ir.model.data"] = [
            {"id": 1, "module": "mail", "name": "mail_activity_data_todo", "res_id": 4}
        ]
        self.records["ir.model.fields"] = [{"id": 1, "model": "sale.order", "name": "opportunity_id"}]

    def _keep(self, model: str, vals: dict[str, Any]) -> Any:
        rows = self.records.setdefault(model, [])
        made: dict[str, Any] = {
            "id": 100 + len(rows),
            "create_uid": 2,
            "create_date": f"{stamp():%Y-%m-%d %H:%M:%S}",
        }
        for _, _, line in vals.get("order_line", []):
            self._keep("sale.order.line", line | {"order_id": made["id"]})
        if model == "mail.activity":
            made["res_model"] = {1: "crm.lead", 2: "res.partner"}[vals["res_model_id"]]
        rows.append(vals | made)
        return made["id"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = json.loads(request.content)["params"]
        if params["method"] == "authenticate":
            return super().handler(request)
        _db, _uid, _key, model, method, args, kwargs = params["args"]
        result: Any
        if method == "create":
            result = self._keep(model, args[0])
        elif method == "message_post":
            body = f"<p>{kwargs['body'].replace('&', '&amp;')}</p>"
            result = self._keep("mail.message", {"model": model, "res_id": args[0][0], "body": body})
        elif method == "write":
            for _, _, line in args[1].get("order_line", []):
                self._keep("sale.order.line", line | {"order_id": args[0][0]})
            result = True
        else:
            got = super().handler(request)
            rows = json.loads(got.content)["result"]
            if method == "search_read":
                for r in rows:
                    for name in ("partner_id", "product_id"):
                        if isinstance(r.get(name), int):
                            r[name] = [r[name], "a name"]
            result = rows
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


Build = Callable[[httpx.AsyncBaseTransport], CRM]
HOOK = "https://acme.bitrix24.ru/rest/1/supersecret123/"
BUILD: dict[str, tuple[Callable[[], Any], Build]] = {
    "bitrix24": (Portal, lambda t: Bitrix24(HOOK, rate=1000, retry=FAST, transport=t)),
    "amocrm": (
        Amo,
        lambda t: AmoCRM("acme", StaticToken("t", crm="amocrm"), rate=1000, retry=FAST, transport=t),
    ),
    "zoho": (
        Zoho,
        lambda t: ZohoCRM(
            "www.zohoapis.com", StaticToken("t", crm="zoho"), rate=1000, retry=FAST, transport=t
        ),
    ),
    "odoo": (
        OdooServer,
        lambda t: Odoo(
            "https://odoo.example.com", "db", "u", "key", trusted_url=True, rate=1000, retry=FAST, transport=t
        ),
    ),
}


def wire(server: Any) -> httpx.AsyncBaseTransport:
    return server.transport() if isinstance(server, FakeOdoo) else server


Make = Callable[[CRM], Awaitable[Any]]
MAKES: dict[str, Make] = {
    "company": lambda crm: crm.create_company(COMPANY),
    "contact": lambda crm: crm.create_contact(CONTACT),
    "nameless": lambda crm: crm.create_contact(ContactIn("Boris")),
    "product": lambda crm: crm.create_product(ProductIn("Cable", Decimal("10.25"), "C-1")),
    "deal": lambda crm: crm.create_deal(DealIn("Order", (LINE,), company_id="3", contact_id="4")),
    "note": lambda crm: crm.add_note("5", "A «note» & more\n2 lines"),
    "file": lambda crm: crm.attach_file("5", FileIn("a.txt", b"x")),
    "task": lambda crm: crm.add_task("5", TASK),
    "client task": lambda crm: crm.add_client_task(TASK, company_id="6"),
}
#: the request that makes the record, and where the server keeps it
CASES: dict[str, dict[str, tuple[str, str]]] = {
    "bitrix24": {
        "company": ("crm.company.add", "crm.company.list"),
        "contact": ("crm.contact.add", "crm.contact.list"),
        "nameless": ("crm.contact.add", "crm.contact.list"),
        "product": ("crm.product.add", "crm.product.list"),
        "deal": ("crm.deal.add", "crm.deal.list"),
        "note": ("crm.timeline.comment.add", "crm.timeline.comment.list"),
        "file": ("crm.timeline.comment.add", "crm.timeline.comment.list"),
        "task": ("crm.activity.todo.add", "crm.activity.list"),
        "client task": ("crm.activity.todo.add", "crm.activity.list"),
    },
    "amocrm": {
        "company": ("POST /companies", "companies"),
        "contact": ("POST /contacts", "contacts"),
        "nameless": ("POST /contacts", "contacts"),
        "product": ("POST /catalogs/5/elements", "elements"),
        "deal": ("POST /leads", "leads"),
        "note": ("POST /leads/notes", "notes"),
        "task": ("POST /tasks", "tasks"),
        "client task": ("POST /tasks", "tasks"),
    },
    "zoho": {
        "company": ("POST /Accounts", "Accounts"),
        "contact": ("POST /Contacts", "Contacts"),
        "nameless": ("POST /Contacts", "Contacts"),
        "product": ("POST /Products", "Products"),
        "deal": ("POST /Deals", "Deals"),
        "note": ("POST /Notes", "Notes"),
        "file": ("POST /Deals/5/Attachments", "Attachments"),
        "task": ("POST /Tasks", "Tasks"),
        "client task": ("POST /Tasks", "Tasks"),
    },
    "odoo": {
        "company": ("res.partner create", "res.partner"),
        "contact": ("res.partner create", "res.partner"),
        "nameless": ("res.partner create", "res.partner"),
        "product": ("product.product create", "product.product"),
        "deal": ("crm.lead create", "crm.lead"),
        "note": ("crm.lead message_post", "mail.message"),
        "file": ("ir.attachment create", "ir.attachment"),
        "task": ("mail.activity create", "mail.activity"),
        "client task": ("mail.activity create", "mail.activity"),
    },
}


def kept(server: Any, table: str) -> list[dict[str, Any]]:
    tables = server.records if isinstance(server, FakeOdoo) else server.tables
    return list(tables.get(table, []))


def catalog(server: Any) -> None:
    """The product of ``LINE``, where the adapter reads its price."""
    if isinstance(server, Amo):
        price = {"field_id": 9, "field_code": "PRICE", "values": [{"value": 10.25}]}
        server.tables["elements"] = [
            {"id": 7, "name": "Cable", "created_at": 1, "custom_fields_values": [price]}
        ]


class Unreached(httpx.AsyncBaseTransport):
    """A gateway that answers 502 itself: the request never came to the CRM."""

    def __init__(self, inner: httpx.AsyncBaseTransport, op: str) -> None:
        self.inner, self.op, self.sent = inner, op, 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if operation(request) != self.op:
            return await self.inner.handle_async_request(request)
        self.sent += 1
        return httpx.Response(502, text="<html>")


def made_id(made: Any) -> str:
    return made if isinstance(made, str) else str(made.id)


@pytest.mark.parametrize("status", [None, 502])
@pytest.mark.parametrize(("name", "what"), [(n, w) for n, cases in CASES.items() for w in cases])
async def test_a_record_whose_answer_was_lost_is_found_not_made_again(
    name: str, what: str, status: int | None
) -> None:
    make_server, build = BUILD[name]
    server = make_server()
    if what == "deal":
        catalog(server)
    op, table = CASES[name][what]
    lost = LostAnswer(wire(server), lambda r: operation(r) == op, status=status)
    async with build(lost) as crm:
        made = made_id(await MAKES[what](crm))
    rows = kept(server, table)
    assert lost.sent == len(rows) == 1, rows
    assert made == str(rows[0].get("ID") or rows[0].get("id"))


@pytest.mark.parametrize("name", CASES)
async def test_a_record_that_was_not_made_is_an_error_and_a_stranger_s_like_it_is_left_alone(
    name: str,
) -> None:
    """The gateway answers for a CRM the request never reached; an hour ago somebody made the same contact."""
    make_server, build = BUILD[name]
    server = make_server()
    async with build(wire(server)) as crm:
        await crm.create_contact(CONTACT)
    op, table = CASES[name]["contact"]
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    for row in kept(server, table):
        row |= {"DATE_CREATE": hour_ago.isoformat(), "created_at": int(hour_ago.timestamp())}
        row |= {"Created_Time": hour_ago.isoformat(), "create_date": f"{hour_ago:%Y-%m-%d %H:%M:%S}"}
    gateway = Unreached(wire(server), op)
    async with build(gateway) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.create_contact(CONTACT)
    assert gateway.sent == 1
    assert len(kept(server, table)) == 1


@pytest.mark.parametrize("name", CASES)
async def test_a_second_attempt_finds_what_the_first_one_wrote(name: str) -> None:
    """The first attempt was cut off after the CRM wrote everything: the second one, told since when to look,
    makes nothing. A deal known to be another's is passed over."""
    make_server, build = BUILD[name]
    server = make_server()
    catalog(server)
    began = datetime.now(UTC)
    deal = DealIn("Order", (LINE, NEW_LINE), company_id="3", contact_id="4", total=Decimal(70))

    async def write(crm: CRM) -> tuple[str, ...]:
        company = await crm.create_company(COMPANY)
        contact = await crm.create_contact(CONTACT, company_id=company)
        made = await crm.create_deal(deal)
        note = await crm.add_note(made.id, "A note · 2026-12-30 10:00")
        return company, contact, made.id, note, await crm.add_task(made.id, TASK)

    def count() -> dict[str, int]:
        tables = server.records if isinstance(server, FakeOdoo) else server.tables
        return {k: len(v) for k, v in tables.items() if v}

    async with build(wire(server)) as crm:
        first = await write(crm)
        before = count()
        crm.since = began
        assert await write(crm) == first
        assert count() == before
        crm.taken = frozenset({first[2]})
        assert (await crm.create_deal(deal)).id != first[2]


async def test_lines_added_to_a_deal_are_added_once() -> None:
    """The deal has a row like the added one already: only a row more of its kind says that it is written."""
    portal = Portal()
    portal.rows = [{"PRODUCT_ID": 7, "PRICE": 10.25, "QUANTITY": 3}]
    lost = LostAnswer(portal, lambda r: operation(r) == "crm.item.productrow.add")
    async with BUILD["bitrix24"][1](lost) as crm:
        await crm.add_lines("5", (LINE, LINE))
    assert (len(portal.rows), lost.sent) == (3, 2)

    server = OdooServer()
    server.records["sale.order"] = [{"id": 1, "opportunity_id": 5, "state": "draft"}]
    lost = LostAnswer(server.transport(), lambda r: operation(r) == "sale.order write")
    async with BUILD["odoo"][1](lost) as crm:
        await crm.add_lines("5", (LINE,))
    assert (len(server.records["sale.order.line"]), lost.sent) == (1, 1)

    zoho = Zoho()
    zoho.tables = {"Deals": [{"id": "5", "Deal_Name": "Order"}]}
    lost = LostAnswer(zoho, lambda r: operation(r) == "POST /Quotes")
    async with BUILD["zoho"][1](lost) as crm:
        other = DealLine("Cable", Decimal(9), Decimal(1), product_id="7")
        zoho.tables["Quotes"] = [
            {"id": "50", "Subject": "+ Order", "Created_Time": stamp().isoformat(), "Quoted_Items": []}
        ]
        await crm.add_lines("5", (other,))
    assert (len(zoho.tables["Quotes"]), lost.sent) == (2, 1)


async def test_lines_that_were_not_added_are_an_error_whatever_the_deal_has() -> None:
    portal = Portal()
    portal.rows = [{"PRODUCT_ID": 7, "PRICE": 10.25, "QUANTITY": 3}]  # just the same
    async with BUILD["bitrix24"][1](Unreached(portal, "crm.item.productrow.add")) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.add_lines("5", (LINE,))
    zoho = Zoho()
    zoho.tables = {"Deals": [{"id": "5", "Deal_Name": "Order"}]}
    item = {"Product_Name": {"id": "7"}, "Quantity": 3, "List_Price": 1}  # of another price
    zoho.tables["Quotes"] = [
        {"id": "50", "Subject": "+ Order", "Created_Time": stamp().isoformat(), "Quoted_Items": [item]}
    ]
    async with BUILD["zoho"][1](Unreached(zoho, "POST /Quotes")) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.add_lines("5", (LINE,))


async def test_a_tax_number_and_a_link_are_written_once() -> None:
    portal = Portal()
    lost = LostAnswer(portal, lambda r: operation(r) == "crm.requisite.add")
    async with BUILD["bitrix24"][1](lost) as crm:
        await crm.create_company(COMPANY)
    assert len(portal.tables["crm.requisite.list"]) == lost.sent == 1
    lost = LostAnswer(portal, lambda r: operation(r) == "crm.contact.company.add", status=504)
    async with BUILD["bitrix24"][1](lost) as crm:
        assert await crm.link_contact("4", "3")
    assert len(portal.bound) == lost.sent == 1


async def test_the_clock_of_the_crm_is_the_one_its_records_are_dated_by() -> None:
    """The server is a day behind: a record it dates yesterday is the one just made."""
    behind = timedelta(days=1)

    class Late(Portal):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            resp = await super().handle_async_request(request)
            resp.headers["Date"] = format_datetime(datetime.now(UTC) - behind, usegmt=True)
            for row in self.tables["crm.contact.list"]:
                row.setdefault("dated", row.update(DATE_CREATE=(stamp() - behind).isoformat()))
            return resp

    portal = Late()
    lost = LostAnswer(portal, lambda r: operation(r) == "crm.contact.add")
    async with BUILD["bitrix24"][1](lost) as crm:
        assert await crm.create_contact(CONTACT) == portal.tables["crm.contact.list"][0]["ID"]
    assert lost.sent == 1


# --- the core ---


@pytest.mark.parametrize(
    ("answer", "requests"),
    [
        (httpx.ReadTimeout("x"), 1),
        (httpx.WriteError("x"), 1),
        (httpx.RemoteProtocolError("x"), 1),
        (httpx.Response(500), 1),
        (httpx.Response(504), 1),
        (httpx.ConnectError("x"), 2),
        (httpx.ConnectTimeout("x"), 2),
        (httpx.Response(429), 2),
        (httpx.Response(503, text="limit"), 2),
    ],
)
async def test_a_request_that_makes_a_record_is_repeated_only_when_it_was_not_run(
    answer: httpx.Response | Exception, requests: int
) -> None:
    seen = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        if seen > 1:
            return httpx.Response(200, text="ok")
        if isinstance(answer, Exception):
            raise answer
        return answer

    def core() -> HttpCore:
        nonlocal seen
        seen = 0
        return HttpCore("t", limiter=RateLimiter(1000), retry=FAST, transport=httpx.MockTransport(handler))

    async def send(once: bool) -> httpx.Response:
        return await core().send(
            "POST", "https://x.example/", once=once, retry_if=lambda r: r.text == "limit"
        )

    if requests == 1 and isinstance(answer, Exception):
        with pytest.raises(CrmUnavailable) as err:
            await send(True)
        assert err.value.code == http.UNCONFIRMED
    else:
        assert (await send(True)).status_code == (200 if requests == 2 else answer.status_code)  # type: ignore[union-attr]
    assert seen == requests
    assert (await send(False)).text == "ok"  # a reading is repeated as before
    assert seen == 2


async def test_a_batch_is_repeated_unless_it_makes_a_record() -> None:
    asked = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        return httpx.Response(502) if asked == 1 else httpx.Response(200, json={"result": {}})

    async with Bitrix24(HOOK, rate=1000, retry=FAST, transport=httpx.MockTransport(handler)) as crm:
        await crm.call("batch", {"cmd": {"a": "crm.deal.list?start=0", "b": "crm.deal.get?id=1"}})
        assert asked == 2
        asked = 0
        with pytest.raises(CrmError):
            await crm.call("batch", {"cmd": {"a": "crm.deal.list?start=0", "b": "crm.deal.add?x=1"}})
        assert asked == 1


async def test_looking_for_a_lost_record_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CRM went away with the answer: the error comes when the time for looking is over."""
    monkeypatch.setattr("alnuzum_crm.base.LOOK_SECONDS", 0.05)

    async def handler(request: httpx.Request) -> httpx.Response:
        if operation(request) == "crm.contact.add":
            raise httpx.ReadTimeout("x", request=request)
        raise httpx.ConnectError("x", request=request)

    slow = RetryPolicy(max_retries=3, backoff=0.03)
    async with Bitrix24(HOOK, rate=1000, retry=slow, transport=httpx.MockTransport(handler)) as crm:
        with pytest.raises(CrmUnavailable) as err:
            await crm.create_contact(CONTACT)
    assert err.value.code == http.UNCONFIRMED


def test_the_same_note_and_deadline() -> None:
    assert same_text("Head · 2026-12-30 10:01\r\n«a &amp; b»", "Head · 2026-12-30 09:14\n«a & b»")
    assert same_text("<p>a &lt;b&gt;</p>", "a <b>", markup=True)
    assert not same_text("Head · 2026-12-30 10:01 one", "Head · 2026-12-30 10:01 two")
    assert not same_text(None, "x")
    began = datetime.now(UTC) - timedelta(minutes=10)
    assert same_due(NOW + timedelta(minutes=9), NOW, began)
    assert not same_due(NOW + timedelta(minutes=15), NOW, began)
    assert not same_due(None, NOW, began)


@pytest.mark.parametrize("piece", ["<", "&", "&#", "1", " ", "2026-12-30 ", "<a", "&#60;", "&quot"])
async def test_a_hostile_answer_to_the_search_of_a_note_takes_no_time(piece: str) -> None:
    """Fifty new notes of the largest size on the deal, none of them ours: comparing them holds up the others
    for a moment (36 s with a tag looked for from every «<» to the end of the text)."""
    long = (piece * 50_000)[:50_000]
    crm = BUILD["odoo"][1](OdooServer().transport())
    rows = [{"id": i, "create_date": f"{stamp():%Y-%m-%d %H:%M:%S}", "body": long} for i in range(1, 51)]
    sent = "a long note " * 750  # nine thousand characters: the longest of the solutions
    began = time.perf_counter()
    found = crm._new(
        rows,
        NOW,
        lambda r: datetime.fromisoformat(r["create_date"]).replace(tzinfo=UTC),
        lambda r: same_text(r["body"], sent, markup=True),
    )
    assert found == []
    assert time.perf_counter() - began < 1.0
    await crm.aclose()


def test_texts_are_compared_of_the_records_just_made_only() -> None:
    crm = BUILD["bitrix24"][1](Portal())
    old = [{"ID": str(i), "at": NOW - timedelta(hours=1)} for i in range(5)]
    seen: list[str] = []
    new = {"ID": "9", "at": NOW + timedelta(seconds=1)}

    def same(row: dict[str, Any]) -> bool:
        seen.append(row["ID"])
        return True

    assert crm._new([*old, new], NOW, lambda r: r["at"], same) == ["9"]
    assert seen == ["9"]
    assert not same_text("&#" + "9" * 5000 + ";", "9" * 5000)
