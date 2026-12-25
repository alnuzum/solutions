"""An order goes into a self-hosted Bitrix24 that lacks a method, through the real adapter: what is written
stays, the run names the method, and a retry after the update adds the rest to the same deal."""

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.errors import CrmUnsupported
from alnuzum_crm.testing import NO_METHOD, bare_portal

from .conftest import Browser, choose_first, rows, run_id

HOOK = "https://b24.example.com/rest/1/whsecrettoken123456/"


class Portal:
    """The writing side of a portal in memory."""

    def __init__(self, *missing: str) -> None:
        self.missing = set(missing)
        self.made: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1].removesuffix(".json")
        body = json.loads(request.content)
        if method in self.missing:
            return httpx.Response(404, json=NO_METHOD)
        if method == "batch":  # searches alone: nobody is found
            found = {"result": {k: [] for k in body["cmd"]}, "result_error": []}
            return httpx.Response(200, json={"result": found})
        if method.endswith((".add", ".set")):
            self.made.append((method, body))
        result: Any = []
        if method.endswith(".add"):
            result = {"id": 900} if method == "crm.activity.todo.add" else 500 + len(self.made)
        elif method == "crm.deal.productrows.set":
            result = True
        elif method == "crm.currency.base.get":
            result = "RUB"
        elif method == "crm.deal.get":
            fields = next(b for m, b in self.made if m == "crm.deal.add")["fields"]
            result = {"ID": str(body["id"]), "STAGE_SEMANTIC_ID": "P"} | fields
        elif method == "crm.deal.productrows.get":
            result = next(b for m, b in self.made if m == "crm.deal.productrows.set")["rows"]
        return httpx.Response(200, json={"result": result})

    def calls(self, method: str) -> int:
        return sum(m == method for m, _ in self.made)


async def on_the_portal(make: Any, portal: Portal) -> tuple[Browser, str]:
    """An order read against the demo catalog, about to be written into the portal."""
    h = await make(choose_first())
    h.crm.products = [replace(p, id=p.id[1:]) for p in h.crm.products]

    def adapter(*_: Any) -> Bitrix24:
        crm = Bitrix24(HOOK, rate=1000, transport=httpx.MockTransport(portal))
        crm.list_products = h.crm.list_products  # type: ignore[method-assign]
        return crm

    h.app.state.connectors.adapter = adapter
    b = Browser(h.app)
    return b, run_id(await b.order(sample="order-ru.xlsx"))


async def test_without_the_method_of_tasks_the_deal_is_written_once(make: Any, engine: AsyncEngine) -> None:
    portal = Portal("crm.activity.todo.add")
    b, rid = await on_the_portal(make, portal)
    for _ in range(2):  # a retry before the update meets the same and writes nothing twice
        resp = await b.decide(rid, {"action": "write"})
        assert resp.headers["location"].endswith("?n=failed")
        ((status, error, steps),) = await rows(engine, "SELECT status, error, steps FROM orders_runs")
        assert (status, error) == ("failed", "lacks:crm.activity.todo.add")
        assert steps == ["deal", "note"]
    assert set(await rows(engine, "SELECT ok, error FROM crm_writes")) == {
        (False, "lacks:crm.activity.todo.add")
    }
    portal.missing.clear()  # the administrator has updated the portal
    assert (await b.decide(rid, {"action": "write"})).headers["location"].endswith("?n=written")
    for method in ("crm.deal.add", "crm.timeline.comment.add", "crm.activity.todo.add"):
        assert portal.calls(method) == 1, method
    assert await rows(engine, "SELECT status, error FROM orders_runs") == [("written", None)]


async def test_a_bare_portal_fails_as_a_live_one() -> None:
    with pytest.raises(CrmUnsupported) as err:
        await bare_portal().add_note("1", "x")
    assert err.value.code == "lacks:crm.timeline.comment.add"
