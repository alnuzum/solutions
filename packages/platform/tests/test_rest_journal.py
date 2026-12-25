"""The journal of requests to the REST of Bitrix24 portals: every way to a portal goes into it, nothing of the
customer does, a removal of the application leaves it, its age ends it."""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from alnuzum_crm.bitrix24 import RestRequest
from alnuzum_platform import rest_journal
from alnuzum_platform.api import sweep, sweep_forever
from alnuzum_platform.db import make_sessionmaker
from alnuzum_platform.rest_journal import RestJournal
from alnuzum_platform.store import ConnectionStore

from .test_bitrix24_app import (  # noqa: F401  (fixtures)
    APP_TOKEN,
    CLIENT_SECRET,
    A,
    B24Net,
    app,
    frame,
    hook,
    install,
    net,
    open_app,
    quick_portals,
    removed,
    short_install_wait,
)
from .test_web import WEBHOOK, Browser, make, rows  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
async def empty_journal(engine: AsyncEngine) -> AsyncIterator[None]:
    """Before as well: every test that starts the app and reaches a portal leaves rows."""
    for step in ("before", "after"):
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM bitrix24_requests"))
        if step == "before":
            yield


async def journal(app: FastAPI, engine: AsyncEngine) -> list[tuple[Any, ...]]:  # noqa: F811
    await app.state.rest_journal.flush()
    found = await rows(engine, "SELECT portal, method, status, error FROM bitrix24_requests ORDER BY id")
    return [tuple(r) for r in found]


def pages(app: FastAPI) -> list[str]:  # noqa: F811
    """Every address that answers GET, those of the solutions too."""
    nested = [getattr(r, "original_router", None) for r in app.routes]
    routes: list[Any] = [*app.routes, *(r for router in nested if router is not None for r in router.routes)]
    return [r.path for r in routes if "GET" in (getattr(r, "methods", None) or ())]


def request(at: datetime | None = None, portal: str = A, **kw: Any) -> RestRequest:
    base: dict[str, Any] = {"method": "crm.deal.list", "status": 200, "error": None, "ms": 12}
    return RestRequest(at or datetime.now(UTC), portal, **(base | kw))


async def test_every_way_to_a_portal_goes_into_the_journal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(app, net)
    assert [r[1] for r in await journal(app, engine)] == [
        "user.admin",
        "event.get",
        "event.bind",
        "event.bind",
    ]
    async with frame(app) as f:
        step = f"/hooks/bitrix24/events?DOMAIN={A}&LANG=ru"
        form = {"REFRESH_ID": net.issue(A), "member_id": "a" * 32}
        assert (await f.post(step, data=form)).status_code == 200  # the installation step of the Market
        assert (await open_app(f, net)).status_code == 200
    b = Browser(app)
    conn = await b.connect_bitrix24(WEBHOOK)  # a pasted webhook is asked, then written with
    await b.post(f"/ru/connections/{conn}/check")
    await sweep(app.state.store, app.state.connectors)  # both connections checked
    await removed(app, net)  # the portal is asked whether the application is there
    found = await journal(app, engine)
    sent = [r.url for r in net.requests if "/rest/" in r.url.path]
    assert [(p, m) for p, m, _, _ in found] == [
        (url.host, url.path.rsplit("/", 1)[1].removesuffix(".json")) for url in sent
    ]
    assert {"app.info", "crm.currency.base.get", "crm.deal.list", "event.bind"} <= {m for _, m, _, _ in found}
    assert (A, "app.info", 401, "APPLICATION_NOT_FOUND") in found


async def test_a_removal_leaves_the_journal_and_erases_the_rest(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(app, net)
    async with frame(app) as f:
        assert (await open_app(f, net)).status_code == 200
    before = await journal(app, engine)
    assert before
    await removed(app, net)
    assert await rows(engine, "SELECT id FROM crm_connections") == []
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    assert (await journal(app, engine))[: len(before)] == before
    # what the store empties at a removal is every table with such a column (``_purge_rows``)
    columns = await rows(
        engine, "SELECT column_name FROM information_schema.columns WHERE table_name = 'bitrix24_requests'"
    )
    assert {c for (c,) in columns} == {"id", "at", "portal", "method", "status", "error", "ms", "nested"}


async def test_no_token_address_or_value_in_the_journal_or_the_log(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    await install(app, net)
    async with frame(app) as f:
        await open_app(f, net)
    b = Browser(app)
    conn = await b.connect_bitrix24(WEBHOOK)
    # the portal quotes everything it was sent, in the code of the error and in its text
    said: list[str] = []

    def quotes(r: httpx.Request) -> httpx.Response:
        said.append(f"{r.url} {r.content.decode()}")
        body = json.loads(r.content or b"{}")
        code = body.get("auth") or str(r.url)
        return httpx.Response(400, json={"error": code, "error_description": said[-1]})

    net.portal_says = quotes
    await b.post(f"/ru/connections/{conn}/check")
    await sweep(app.state.store, app.state.connectors)
    net.portal_says = lambda r: httpx.Response(200, text=f"<html>{r.url} {r.content.decode()}</html>")
    await sweep(app.state.store, app.state.connectors)
    assert said
    found = await journal(app, engine)
    assert {"other", "no_json"} <= {e for _, _, _, e in found}
    dump = json.dumps([[str(v) for v in r] for r in await rows(engine, "SELECT * FROM bitrix24_requests")])
    for value in ("whsecrettoken123456", "/rest/", "AT-", "RT-", APP_TOKEN[A], CLIENT_SECRET, "e2e"):
        assert value not in dump, value
    for value in ("whsecrettoken123456", "AT-RT-", APP_TOKEN[A], CLIENT_SECRET):
        assert value not in caplog.text, value


async def test_the_journal_is_seen_nowhere_outside(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    app.state.rest_journal.record(request(portal="marker.bitrix24.kz", method="marker.method"))
    await app.state.rest_journal.flush()
    b = Browser(app)
    conn = await b.connect_bitrix24(WEBHOOK)
    paths = pages(app)
    assert {"/connections", "/{lang}/connections/{conn_id}", "/{lang}/orders", "/b24/app"} <= set(paths)
    fill = {"lang": "ru", "crm": "bitrix24", "conn_id": conn, "doc": "privacy", "slug": "orders"}
    for path in paths:
        for name, value in fill.items():
            path = path.replace(f"{{{name}}}", value)
        for client in (b.http, hook(app)):
            resp = await client.get(path.replace("{run_id}", str(uuid.uuid4())))
            assert "marker" not in resp.text, path


async def test_the_policy_names_the_journal_and_its_term(app: FastAPI) -> None:  # noqa: F811
    days = rest_journal.KEEP.days
    assert days >= 3  # what the Market asks for
    ru = (await hook(app).get("/ru/legal/privacy")).text
    en = (await hook(app).get("/en/legal/privacy")).text
    assert "журнал запросов" in ru and f"хранится {days} дней и затем стирается" in ru
    assert "journal of requests" in en and f"kept for {days} days and then erased" in en
    # the journal outlives the application, so the removal no longer takes "all" the data
    assert "удаляются все данные этого портала" not in ru and "all data of this portal" not in en
    assert "Редакция от 25 декабря 2026" in ru and "Version of 25 December 2026" in en


# --- writing and keeping ---


async def test_a_call_does_not_wait_for_a_database_that_is_down(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = app.state.rest_journal
    working = kept._sessions

    def down() -> Any:
        raise ConnectionError("the database is away")

    monkeypatch.setattr(kept, "_sessions", type("Down", (), {"begin": staticmethod(down)}))
    started = time.monotonic()
    b = Browser(app)
    await b.connect_bitrix24(WEBHOOK)
    assert time.monotonic() - started < 5
    with pytest.raises(ConnectionError):
        await kept.flush()
    monkeypatch.setattr(kept, "_sessions", working)
    assert [m for _, m, _, _ in await journal(app, engine)] == ["crm.deal.list"]  # it waited


async def test_the_writer_goes_on_after_a_failure_and_says_what_was_lost(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(rest_journal, "EVERY", 0.02)
    monkeypatch.setattr(rest_journal, "KEPT", 2)
    kept = RestJournal(make_sessionmaker(engine))
    real, fails = kept.flush, 3

    async def flaky() -> None:
        nonlocal fails
        if fails:
            fails -= 1
            raise ConnectionError("secret text of the driver")
        await real()

    monkeypatch.setattr(kept, "flush", flaky)
    for _ in range(3):
        kept.record(request())
    task = asyncio.create_task(kept.run())
    for _ in range(200):
        await asyncio.sleep(0.02)
        if "lost while" in caplog.text:
            break
    task.cancel()
    assert len(await rows(engine, "SELECT id FROM bitrix24_requests")) == 2
    assert caplog.text.count("not written, rows wait (ConnectionError)") == 1
    assert "1 row(s) lost" in caplog.text and "secret text" not in caplog.text


async def test_a_process_that_stops_writes_the_last_rows(
    make: Callable[..., FastAPI],  # noqa: F811
    engine: AsyncEngine,
) -> None:
    built = make()
    async with built.router.lifespan_context(built):
        built.state.rest_journal.record(request(method="last.one"))
    assert [m for (m,) in await rows(engine, "SELECT method FROM bitrix24_requests")] == ["last.one"]


async def test_a_row_longer_than_its_columns_does_not_hold_up_the_rest(engine: AsyncEngine) -> None:
    kept = RestJournal(make_sessionmaker(engine))
    kept.record(request(portal="p" * 400, method="m" * 400, error="e" * 400, nested={"crm.deal.get": 50}))
    kept.record(request(status=None, error="ConnectTimeout"))
    await kept.flush()
    found = await rows(
        engine,
        "SELECT length(portal), length(method), length(error), status, nested FROM bitrix24_requests ORDER BY id",
    )
    assert [tuple(r) for r in found] == [
        (255, 120, 60, 200, {"crm.deal.get": 50}),
        (len(A), len("crm.deal.list"), len("ConnectTimeout"), None, None),
    ]


async def test_the_sweep_ends_the_journal_after_seven_days_whatever_else_fails(
    app: FastAPI,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    for days, name in ((7.1, "old"), (6.9, "kept"), (3.0, "asked.for"), (0, "new")):
        app.state.rest_journal.record(request(now - timedelta(days=days), method=name))
    await app.state.rest_journal.flush()

    async def broken(*args: Any) -> Any:
        raise RuntimeError

    monkeypatch.setattr(ConnectionStore, "list_active", broken)
    task = asyncio.create_task(sweep_forever(app, 0))
    for _ in range(100):
        await asyncio.sleep(0.02)
        left = {m for (m,) in await rows(engine, "SELECT method FROM bitrix24_requests")}
        if "old" not in left:
            break
    task.cancel()
    assert left == {"kept", "asked.for", "new"}
