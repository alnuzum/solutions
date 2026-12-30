"""Contract tests: each adapter replays the traffic of its last live E2E run.

The recordings (``cassettes/``) are written by ``RECORD=1 pytest -m e2e``; a change in what an
adapter sends (method, URL, JSON-RPC call) or in how it reads the answers fails here first.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from alnuzum_crm.amocrm import AmoCRM, Kommo
from alnuzum_crm.base import CRM
from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.odoo import Odoo
from alnuzum_crm.testing import (
    TECH_GUARD,
    ConformanceError,
    Replayer,
    check_room,
    clients_in_account,
    describe_jsonrpc,
    run_conformance,
)
from alnuzum_crm.tokens import StaticToken
from alnuzum_crm.zoho import ZohoCRM

CASSETTES = Path(__file__).parent / "cassettes"
FAST = 1000.0

BUILD: dict[str, Callable[[httpx.AsyncBaseTransport], CRM]] = {
    "amocrm": lambda t: AmoCRM(
        "example.amocrm.ru", StaticToken("TOKEN", crm="amocrm"), rate=FAST, transport=t
    ),
    "kommo": lambda t: Kommo("example.kommo.com", StaticToken("TOKEN", crm="kommo"), rate=FAST, transport=t),
    "bitrix24": lambda t: Bitrix24(
        "https://example.bitrix24.ru/rest/1/WEBHOOKTOKEN/", rate=FAST, transport=t
    ),
    "zoho": lambda t: ZohoCRM(
        "https://www.zohoapis.com", StaticToken("TOKEN", crm="zoho"), rate=FAST, transport=t
    ),
    "odoo": lambda t: Odoo(
        "https://odoo.example.com", "e2e", "admin", "KEY", trusted_url=True, rate=FAST, transport=t
    ),
}


class SinceRecorded(httpx.AsyncBaseTransport):
    """The Bitrix24 recording (09.11.2026) is older than the BIN and the IIN: the search of a company was one
    request, now it is a batch of three, and the fields of the preset were not read. The recording stays as it
    was made; what it does not hold is answered as the documentation says (the pages of
    ``test_bitrix24_tax_numbers``), and the rest of the batch goes to the recording as the request it was.

    A search of deals was a request for each list, now it is three batches: each of their commands takes the
    next recorded request of its method among those of the searches. The rows of a deal were not read before
    one is added to it."""

    SEARCHED = ("crm.deal.list", "crm.company.list", "crm.contact.list")

    def __init__(self, replay: Replayer) -> None:
        self.replay = replay
        self.answered: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        base, _, method = str(request.url).rpartition("/")
        cmds = json.loads(request.content or b"{}").get("cmd", {}) if method == "batch.json" else {}
        if method == "crm.requisite.preset.field.list.json":
            self.answered.append("fields")
            field = {"ID": 1, "FIELD_NAME": "RQ_INN", "FIELD_TITLE": "", "IN_SHORT_LIST": "Y", "SORT": 510}
            return httpx.Response(200, json={"result": [field]}, request=request)
        following = self.replay.calls[self.replay.position]["url"]
        if method == "crm.deal.productrows.get.json" and following.endswith("/crm.item.productrow.add.json"):
            self.answered.append("rows")
            return httpx.Response(200, json={"result": []}, request=request)
        if cmds and {cmd.partition("?")[0] for cmd in cmds.values()} <= set(self.SEARCHED):
            return await self._search(base, cmds, request)
        if set(cmds) != {"inn", "bin", "iin"}:
            return await self.replay.handle_async_request(request)
        self.answered.append("bin, iin")
        inn = await self.replay.handle_async_request(
            httpx.Request("POST", f"{base}/{cmds['inn'].partition('?')[0]}.json")
        )
        # that request read ENTITY_ID alone; now the field of the filter is read as well
        number = dict(parse_qsl(cmds["inn"].partition("?")[2]))["filter[RQ_INN]"]
        rows = [row | {"RQ_INN": number} for row in json.loads(inn.content)["result"]]
        done = {"inn": rows, "bin": [], "iin": []}
        return httpx.Response(200, json={"result": {"result": done, "result_error": []}}, request=request)

    async def _search(self, base: str, cmds: dict[str, str], request: httpx.Request) -> httpx.Response:
        self.answered.append("search")
        calls, done = self.replay.calls, {}
        for key, cmd in cmds.items():
            url = f"{base}/{cmd.partition('?')[0]}.json"
            at = here = self.replay.position
            while calls[at]["url"] != url:
                at += 1
                assert calls[at]["url"].endswith(tuple(f"/{m}.json" for m in self.SEARCHED)), url
            calls.insert(here, calls.pop(at))
            got = await self.replay.handle_async_request(httpx.Request("POST", url))
            done[key] = json.loads(got.content)["result"]
        return httpx.Response(200, json={"result": {"result": done, "result_error": []}}, request=request)


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.parametrize("name", sorted(BUILD))
async def test_replay_conformance(name: str) -> None:
    describe = describe_jsonrpc if name == "odoo" else None
    replay = Replayer(CASSETTES / f"{name}.json", describe=describe)
    since = SinceRecorded(replay)
    async with BUILD[name](since if name == "bitrix24" else replay) as crm:
        steps = await run_conformance(
            crm, replay.meta["run_id"], sleep=_no_sleep, now=datetime(2026, 11, 9, tzinfo=UTC)
        )
    assert "test records removed" in steps
    assert "deal read back with lines" in steps
    assert "deal moved, amount set, products added" in steps
    assert replay.exhausted, f"{len(replay.calls) - replay.position} recorded calls were not made"
    # one request more for a company made with a tax number, none for the search of one
    if name == "bitrix24":
        assert since.answered.count("fields") == 1 and "bin, iin" in since.answered
        assert since.answered.count("rows") == 1
        assert since.answered.count("search") == 3 * 3 - 1  # the title is of no company and no contact


#: the CRMs whose live E2E runs on a pool of records kept between runs (technical accounts)
POOLED = ("amocrm", "kommo")


@pytest.mark.parametrize("name", POOLED)
async def test_replay_on_the_pool(name: str) -> None:
    """A run on the pool finds the company, the contacts and the catalog product, frees them and creates none;
    the one new catalog element (the deal's line without a product) is deleted at the end."""
    replay = Replayer(CASSETTES / f"{name}-pool.json")
    async with BUILD[name](replay) as crm:
        steps = await run_conformance(
            crm, replay.meta["run_id"], sleep=_no_sleep, now=datetime(2026, 11, 9, tzinfo=UTC), pool=True
        )
    assert steps[0] == "company found in the pool"
    assert "found contact linked to the company" in steps
    assert "test records removed" in steps
    assert replay.exhausted, f"{len(replay.calls) - replay.position} recorded calls were not made"
    creates = [
        c["url"]
        for c in replay.calls
        if c["method"] == "POST" and c["url"].endswith(("/api/v4/companies", "/api/v4/contacts"))
    ]
    assert creates == []
    unlinked = [c["url"].rsplit("/", 3)[-3] for c in replay.calls if c["url"].endswith("/unlink")]
    assert sorted(unlinked) == ["companies", "contacts", "contacts"], unlinked
    elements = [c for c in replay.calls if c["method"] == "POST" and c["url"].endswith("/elements")]
    assert len(elements) == 1 and '"E2E service ' in elements[0]["body"]
    assert replay.calls[-1]["url"].endswith("/api/v2/catalog_elements")


async def test_the_pool_is_for_the_amocrm_family() -> None:
    replay = Replayer(CASSETTES / "bitrix24.json")
    async with BUILD["bitrix24"](replay) as crm:
        with pytest.raises(ConformanceError, match="amoCRM family"):
            await run_conformance(crm, replay.meta["run_id"], sleep=_no_sleep, pool=True)
    assert replay.position == 0


async def test_contacts_and_companies_are_counted_page_by_page() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.path} {request.url.params['page']}")
        if request.url.path.endswith("/companies"):
            return httpx.Response(204)
        if request.url.params["page"] == "1":
            page = {
                "_embedded": {"contacts": [{"id": i} for i in range(250)]},
                "_links": {"next": {"href": "page 2"}},
            }
        else:
            page = {"_embedded": {"contacts": [{"id": 1}, {"id": 2}]}, "_links": {}}
        return httpx.Response(200, json=page)

    async with BUILD["amocrm"](httpx.MockTransport(answer)) as crm:
        assert isinstance(crm, AmoCRM)
        assert await clients_in_account(crm) == 252
    assert seen == ["/api/v4/contacts 1", "/api/v4/contacts 2", "/api/v4/companies 1"]


async def test_open_deals_are_counted_page_by_page_without_the_won_and_lost() -> None:
    """A technical account keeps 100 open deals: every page is read, won (142) and lost (143) left out."""
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.path} {request.url.params['page']}")
        if request.url.params["page"] == "1":
            leads = [{"id": i, "status_id": (142, 143, 5001)[i % 3]} for i in range(250)]
            page = {"_embedded": {"leads": leads}, "_links": {"next": {"href": "page 2"}}}
        else:
            page = {"_embedded": {"leads": [{"id": 1, "status_id": 5002}, {"id": 2, "status_id": 143}]}}
        return httpx.Response(200, json=page)

    async with BUILD["kommo"](httpx.MockTransport(answer)) as crm:
        assert isinstance(crm, AmoCRM)
        assert await crm.open_deals() == 83 + 1  # 250 // 3 of the first page in stage 5001, one of the second
    assert seen == ["/api/v4/leads 1", "/api/v4/leads 2"]

    async with BUILD["amocrm"](httpx.MockTransport(lambda r: httpx.Response(204))) as crm:
        assert isinstance(crm, AmoCRM)
        assert await crm.open_deals() == 0


def test_the_run_stops_near_the_technical_limit() -> None:
    check_room(TECH_GUARD - 1)
    with pytest.raises(ConformanceError) as stop:
        check_room(TECH_GUARD)
    assert str(stop.value) == (
        "account near the technical limit: 90/100, clean up in the browser (see README.md, Tests)"
    )


def test_every_adapter_has_a_recording() -> None:
    want = [*BUILD, *(f"{name}-pool" for name in POOLED)]
    assert sorted(p.stem for p in CASSETTES.glob("*.json")) == sorted(want)
