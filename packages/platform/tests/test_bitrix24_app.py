"""Our Bitrix24 Market application on the platform: installation, the page inside the portal, removal, and who
may do what. The token server and the portals are an ``httpx.MockTransport``; the database is real."""

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from alnuzum_crm import bitrix24
from alnuzum_crm.http import RateLimiter
from alnuzum_platform.api import sweep
from alnuzum_platform.solutions import Solution
from alnuzum_platform.web import bitrix24_app
from alnuzum_platform.web.security import Sessions

from .test_web import ORIGIN, SESSION_SECRET, WEBHOOK, Browser, Net, make, rows  # noqa: F401  (fixture)

CLIENT_ID, CLIENT_SECRET = "app.6000aaaa.1111", "b24-client-secret-for-tests"
A, B = "acme.bitrix24.kz", "other.bitrix24.ru"
MEMBER = {A: "a" * 32, B: "b" * 32}
APP_TOKEN = {A: "apptoken-acme-0123456789", B: "apptoken-other-0123456789"}


class B24Net(Net):
    """Net plus the token server of Bitrix24 applications and the REST of the portals."""

    def __init__(self) -> None:
        super().__init__()
        # refresh token -> (portal, user) it was issued for; each refresh hands out the next one
        self.grants: dict[str, tuple[str, str]] = {}
        self.bound: list[dict[str, Any]] = []
        self.n = 0
        self.access: list[str] = []  # access tokens handed out
        self.expired: set[str] = set()  # ones the portals call expired
        self.bind_fails = False  # event.bind refused by the portal
        self.user_of: dict[str, str] = {}  # access token -> its user; user "1" is the portal's administrator
        # the application's subscriptions in each portal: an update of the application keeps them, only its
        # removal deletes them (apidocs.bitrix24.ru/settings/app-update.html)
        self.handlers: set[tuple[str, str, str]] = set()

    def remove(self, portal: str = A) -> None:
        """The portal removes the application: its subscriptions go and every token of it dies."""
        self.handlers = {h for h in self.handlers if h[0] != portal}
        self.grants = {t: g for t, g in self.grants.items() if g[0] != portal}
        self.expired.update(t for t in self.access if t.endswith(portal))

    def issue(self, portal: str, user: str = "1") -> str:
        self.n += 1
        token = f"RT-{self.n}-{portal}"
        self.grants[token] = (portal, user)
        return token

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "oauth.bitrix24.tech" and path == "/oauth/token/":
            self.requests.append(request)
            q = request.url.params
            found = self.grants.pop(q.get("refresh_token", ""), None)
            if q.get("client_id") != CLIENT_ID or q.get("client_secret") != CLIENT_SECRET or found is None:
                return httpx.Response(200, json={"error": "wrong_client"})
            portal, user = found
            nxt = self.issue(portal, user)
            self.access.append(f"AT-{nxt}")
            self.user_of[f"AT-{nxt}"] = user
            return httpx.Response(
                200,
                json={
                    "access_token": f"AT-{nxt}",
                    "refresh_token": nxt,
                    "expires_in": 3600,
                    "member_id": MEMBER[portal],
                    "user_id": int(user),
                    "client_endpoint": f"https://{portal}/rest/",
                    "scope": "crm,catalog,user_brief",
                },
            )
        if host in (A, B) and path == "/rest/event.bind.json":
            self.requests.append(request)
            if self.bind_fails:
                return httpx.Response(400, json={"error": "ERROR_EVENT", "error_description": "cannot bind"})
            body = json.loads(request.content)
            handler = (host, body["event"], body["handler"])
            if handler in self.handlers:
                # the portal's own words (modules/rest/lib/event.php, checkUniq)
                text = "Unable to set event handler: Handler already binded"
                return httpx.Response(400, json={"error": "ERROR_CORE", "error_description": text})
            self.handlers.add(handler)
            self.bound.append(body)
            return httpx.Response(200, json={"result": True})
        if host in (A, B) and request.url.path.startswith("/rest/") and path.endswith(".json"):
            auth = json.loads(request.content or b"{}").get("auth")
            if auth is not None and auth in self.expired:
                self.requests.append(request)
                return httpx.Response(401, json={"error": "expired_token", "error_description": "expired"})
        if host in (A, B) and path == "/rest/user.admin.json":
            self.requests.append(request)
            auth = json.loads(request.content or b"{}").get("auth", "")
            return httpx.Response(200, json={"result": self.user_of.get(auth) == "1"})
        if host in (A, B) and path.endswith("/crm.deal.list.json"):
            self.requests.append(request)
            return httpx.Response(200, json={"result": [], "total": 0})
        if host in (A, B) and path == "/rest/crm.deal.add.json":
            self.requests.append(request)
            return httpx.Response(200, json={"result": 501})
        if host in (A, B) and path == "/rest/crm.currency.base.get.json":
            self.requests.append(request)
            return httpx.Response(200, json={"result": "KZT"})
        return super().handler(request)


@pytest.fixture(autouse=True)
def short_install_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """An opening of a portal that is not installed waits for its ONAPPINSTALL; here not for long."""
    monkeypatch.setattr(bitrix24_app, "INSTALL_WAIT", 1.0)
    monkeypatch.setattr(bitrix24_app, "INSTALL_POLL", 0.05)


@pytest.fixture(autouse=True)
def quick_portals(monkeypatch: pytest.MonkeyPatch) -> None:
    """The portals here take more than two requests a second."""
    monkeypatch.setattr(bitrix24, "shared_limiter", lambda key, rate: RateLimiter(1000))


@pytest.fixture
def net() -> B24Net:
    return B24Net()


@pytest.fixture
async def app(make: Callable[..., FastAPI], engine: AsyncEngine) -> AsyncIterator[FastAPI]:  # noqa: F811
    built = make(bitrix24_client_id=CLIENT_ID, bitrix24_client_secret=CLIENT_SECRET)
    await make.start(built)  # type: ignore[attr-defined]
    yield built
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM bitrix24_installs"))


def frame(app: FastAPI) -> httpx.AsyncClient:
    """A portal's frame: its own cookie jar, and the headers a browser sends there."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"sec-fetch-dest": "iframe"}
    )


def hook(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


async def install(
    app: FastAPI,
    net: B24Net,
    portal: str = A,
    *,
    token: str | None = None,
    user: str = "1",
    ts: int | str | None = None,
    event: str = "ONAPPINSTALL",
) -> httpx.Response:
    form = {
        "event": event,
        "data[VERSION]": "1",
        "ts": str(int(time.time()) if ts is None else ts),
        "auth[access_token]": "AT-install",
        "auth[refresh_token]": net.issue(portal, user),
        "auth[domain]": portal,
        "auth[member_id]": MEMBER[portal],
        "auth[application_token]": token or APP_TOKEN[portal],
    }
    return await hook(app).post("/hooks/bitrix24/events", data=form)


async def uninstall(
    app: FastAPI,
    portal: str = A,
    *,
    token: str | None = None,
    member: str | None = None,
    ts: int | str | None = None,
) -> None:
    form = {
        "event": "ONAPPUNINSTALL",
        "data[CLEAN]": "1",
        "ts": str(int(time.time()) if ts is None else ts),
        "auth[domain]": portal,
        "auth[member_id]": member or MEMBER[portal],
        "auth[application_token]": token or APP_TOKEN[portal],
    }
    resp = await hook(app).post("/hooks/bitrix24/events", data=form)
    assert resp.status_code == 200


async def open_app(
    client: httpx.AsyncClient,
    net: B24Net,
    portal: str = A,
    *,
    user: str = "1",
    domain: str | None = None,
    member: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    query = urlencode({"DOMAIN": domain or portal, "PROTOCOL": "1", "LANG": "ru", "APP_SID": "x"})
    form = {
        "AUTH_ID": "AT-open",
        "AUTH_EXPIRES": "3600",
        "REFRESH_ID": net.issue(portal, user),
        "member_id": member or MEMBER[portal],
        "status": "F",
    }
    return await client.post(
        f"/b24/app?{query}", data=form, headers={"origin": f"https://{portal}"} | (headers or {})
    )


# --- installation and removal ---


async def test_installation_keeps_a_hash_and_binds_the_removal(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    assert (await install(app, net)).status_code == 200
    found = await rows(engine, "SELECT member_id, portal, app_token_hash FROM bitrix24_installs")
    assert [(m, p) for m, p, _ in found] == [(MEMBER[A], A)]
    assert APP_TOKEN[A] not in found[0][2]  # a hash, not the token
    assert net.bound == [
        {"event": event, "handler": f"{ORIGIN}/hooks/bitrix24/events", "auth": "AT-RT-2-" + A}
        for event in ("ONAPPUNINSTALL", "ONAPPUPDATE")
    ]
    # the administrator's tokens are not kept anywhere
    assert await rows(engine, "SELECT id FROM crm_connections") == []


@pytest.mark.parametrize("case", ["foreign client", "other member", "no app token"])
async def test_an_installation_that_does_not_prove_its_portal_is_ignored(
    app: FastAPI, net: B24Net, engine: AsyncEngine, case: str
) -> None:
    form = {
        "event": "ONAPPINSTALL",
        "auth[refresh_token]": "RT-made-up" if case == "foreign client" else net.issue(A),
        "auth[member_id]": MEMBER[B] if case == "other member" else MEMBER[A],
        "auth[application_token]": "" if case == "no app token" else APP_TOKEN[A],
    }
    assert (await hook(app).post("/hooks/bitrix24/events", data=form)).status_code == 200
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    assert net.bound == []


async def test_events_come_as_json_too_and_junk_is_refused(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    body = {
        "event": "ONAPPINSTALL",
        "auth": {"refresh_token": net.issue(A), "member_id": MEMBER[A], "application_token": APP_TOKEN[A]},
    }
    assert (await hook(app).post("/hooks/bitrix24/events", json=body)).status_code == 200
    assert len(await rows(engine, "SELECT member_id FROM bitrix24_installs")) == 1
    client = hook(app)
    assert (
        await client.post(
            "/hooks/bitrix24/events", content=b"{", headers={"content-type": "application/json"}
        )
    ).status_code == 400
    assert (await client.post("/hooks/bitrix24/events", content=b"x" * 70_000)).status_code == 413
    assert (await client.post("/hooks/bitrix24/events", data={"event": "ONCRMDEALADD"})).status_code == 200


async def test_the_installation_step_binds_the_installation_event_and_finishes(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    """The Market opens the installation address in the portal's frame. The step proves its portal at the token
    server, asks the portal for ``ONAPPINSTALL`` (a portal binds it by itself only without the step) and
    gives a page that calls the portal's installFinish, framed by that portal only. Nothing is kept: the
    installation counts when ``ONAPPINSTALL`` comes and proves itself."""
    url = f"/hooks/bitrix24/events?DOMAIN={A}&PROTOCOL=1&LANG=ru&APP_SID=s"
    form = {"AUTH_ID": "AT-x", "REFRESH_ID": net.issue(A), "member_id": MEMBER[A], "status": "L"}
    step = await frame(app).post(url, data=form)
    assert step.status_code == 200 and step.headers["content-type"].startswith("text/html")
    csp = step.headers["content-security-policy"]
    assert f"frame-ancestors https://{A};" in csp
    assert "script-src https://api.bitrix24.com/api/v1/ 'self'" in csp
    assert "x-frame-options" not in step.headers and "set-cookie" not in step.headers
    assert '<script src="/static/b24-install.js"></script>' in step.text
    assert (await hook(app).get("/static/b24-install.js")).text.count("installFinish") == 1
    assert [b["event"] for b in net.bound] == ["ONAPPINSTALL"]
    assert net.bound[0]["handler"].endswith("/hooks/bitrix24/events")
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    # the event the step asked for makes the installation
    assert (await install(app, net)).status_code == 200
    assert len(await rows(engine, "SELECT member_id FROM bitrix24_installs")) == 1


async def test_an_installation_step_that_does_not_prove_its_portal_binds_nothing(
    app: FastAPI, net: B24Net
) -> None:
    url = f"/hooks/bitrix24/events?DOMAIN={A}"
    good = {"REFRESH_ID": net.issue(A), "member_id": MEMBER[A]}
    for query, form, headers in (
        ("DOMAIN=evil.example.com", good, {}),
        (f"DOMAIN={A}", good, {"origin": "https://evil.example.com"}),
    ):
        refused = await frame(app).post(f"/hooks/bitrix24/events?{query}", data=form, headers=headers)
        assert refused.text == "ok" and refused.headers["x-frame-options"] == "DENY"
    top = await hook(app).post(url, data=good)
    assert top.text == "ok" and "script-src" not in top.headers["content-security-policy"]
    for form in (
        {"member_id": MEMBER[A]},  # no token
        {"REFRESH_ID": "RT-forged", "member_id": MEMBER[A]},  # the token server does not know it
        {"REFRESH_ID": net.issue(B), "member_id": MEMBER[B]},  # another portal's token
        {"REFRESH_ID": net.issue(A), "member_id": MEMBER[B]},  # another portal's member
    ):
        step = await frame(app).post(url, data=form)
        assert (
            step.status_code == 403
            and "installFinish" not in step.text
            and "script-src" not in (step.headers["content-security-policy"])
        )
    assert net.bound == []


async def test_removal_deletes_all_the_portal_keeps_and_only_with_its_token(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    await install(app, net, A)
    await install(app, net, B)
    a1, a2, b1 = frame(app), frame(app), frame(app)
    assert (await open_app(a1, net, A, user="1")).status_code == 200
    assert (await open_app(a2, net, A, user="2")).status_code == 200
    assert (await open_app(b1, net, B)).status_code == 200
    # a webhook connection to the same portal is another way in, the application's removal leaves it
    browser = Browser(app)
    await browser.connect_bitrix24(f"https://{A}/rest/1/whsecrettoken123456/")
    count = "SELECT count(*) FROM crm_connections WHERE crm = 'bitrix24' AND account = '{}'"
    await uninstall(app, A, token="apptoken-guessed-000000")
    await uninstall(app, A, member=MEMBER[B])  # A's token with B's id
    assert (await rows(engine, count.format(MEMBER[A])))[0][0] == 2
    assert (await rows(engine, count.format(MEMBER[B])))[0][0] == 1
    await uninstall(app, A)
    assert (await rows(engine, count.format(MEMBER[A])))[0][0] == 0
    assert (await rows(engine, count.format(MEMBER[B])))[0][0] == 1
    assert (await rows(engine, "SELECT member_id FROM bitrix24_installs")) == [(MEMBER[B],)]
    assert (
        await rows(
            engine,
            f"SELECT count(*) FROM crm_connections WHERE account = '{A}' AND status = 'active'",  # noqa: S608
        )
    )[0][0] == 1
    # the frame of the removed portal has nothing left
    assert "connections/" not in (await a1.get("/ru")).text


async def test_only_an_administrator_installs_so_nobody_else_replaces_the_portals_token(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    """Any employee who opens the application holds a refresh token of it. Posting ONAPPINSTALL with it and a
    token of their own must not replace the portal's application token: else they could erase the portal's
    connections with a removal of their own, and the portal's real removal would no longer match."""
    await install(app, net)
    kept = await rows(engine, "SELECT app_token_hash FROM bitrix24_installs")
    client = frame(app)
    await open_app(client, net, A, user="2")
    assert (await install(app, net, A, token="apptoken-forged-0000000", user="2")).status_code == 200
    assert await rows(engine, "SELECT app_token_hash FROM bitrix24_installs") == kept
    await uninstall(app, A, token="apptoken-forged-0000000")
    assert len(await rows(engine, "SELECT id FROM crm_connections WHERE status = 'active'")) == 1
    await uninstall(app, A)  # the portal's own removal still erases everything
    assert await rows(engine, "SELECT id FROM crm_connections") == []
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    # and a non-administrator cannot install the portal in the first place
    assert (await install(app, net, B, user="2")).status_code == 200
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


async def test_an_installation_whose_removal_event_is_not_bound_does_not_count(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    """Without ONAPPUNINSTALL bound the portal's removal never reaches us, and nothing would delete its data:
    such an installation is not recorded, and the application page asks to install again."""
    net.bind_fails = True
    assert (await install(app, net)).status_code == 200
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    assert (await open_app(frame(app), net)).status_code == 409
    assert await rows(engine, "SELECT id FROM crm_connections") == []


async def test_the_first_opening_waits_for_the_installation_event_that_comes_after_it(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    """After the installation step the portal opens the application page at once, and its ONAPPINSTALL may
    reach us a moment later: the opening waits for it instead of calling the portal not installed."""

    async def late_install() -> httpx.Response:
        await asyncio.sleep(0.3)
        return await install(app, net)

    opened, installed = await asyncio.gather(open_app(frame(app), net), late_install())
    assert installed.status_code == 200
    assert opened.status_code == 200
    assert len(await rows(engine, "SELECT id FROM crm_connections")) == 1


# --- an update of the application, and an installation after a removal nobody told us about ---
# An update is the same installation over the existing one (apidocs.bitrix24.ru/settings/app-update.html): the
# wizard and ONAPPINSTALL again, with a new application token (…/events/safe-event-handlers.html). What tells it
# from an installation after a removal are the portal's subscriptions: an update keeps them.

NEW_TOKEN = "apptoken-acme-version-2-00"


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("events", [("ONAPPINSTALL",), ("ONAPPUPDATE",), ("ONAPPUPDATE", "ONAPPINSTALL")])
async def test_an_update_of_the_application_changes_its_token_and_keeps_the_portals_data(
    app: FastAPI, net: B24Net, engine: AsyncEngine, events: tuple[str, ...]
) -> None:
    now = int(time.time())
    await install(app, net, ts=now - 86400)
    first, second = frame(app), frame(app)
    await open_app(first, net, user="1")
    await open_app(second, net, user="2")
    before = await connections(engine)
    for conn in before:
        await opened_at(engine, conn, now - 86000)
        await wrote_at(engine, conn, f"w-{conn[:4]}", now - 80000)
    written = await kept_rows(engine)
    assert len(before) == 2 and len(written[0]) == 2

    url = f"/hooks/bitrix24/events?DOMAIN={A}&LANG=ru"
    step = await frame(app).post(url, data={"REFRESH_ID": net.issue(A), "member_id": MEMBER[A]})
    assert step.status_code == 200
    for event in events:
        assert (await install(app, net, token=NEW_TOKEN, ts=now, event=event)).status_code == 200
    assert await connections(engine) == before
    assert await kept_rows(engine) == written
    assert "connections/" in (await first.get("/ru")).text

    # from now on the portal signs its events with the new token
    net.remove(A)
    await uninstall(app, ts=now + 1)
    assert await connections(engine) == before
    await uninstall(app, token=NEW_TOKEN, ts=now + 1)
    assert await connections(engine) == set()
    assert await kept_rows(engine) == ([], [])
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


@pytest.mark.parametrize("who", ["not an administrator", "dead token", "other portal"])
async def test_an_update_event_that_does_not_prove_its_portal_changes_no_token(
    app: FastAPI, net: B24Net, engine: AsyncEngine, who: str
) -> None:
    await install(app, net)
    kept = await rows(engine, "SELECT app_token_hash FROM bitrix24_installs")
    refresh = {
        "not an administrator": net.issue(A, "2"),
        "dead token": "RT-dead",
        "other portal": net.issue(B),
    }[who]
    form = {
        "event": "ONAPPUPDATE",
        "ts": str(int(time.time())),
        "auth[refresh_token]": refresh,
        "auth[member_id]": MEMBER[A],
        "auth[application_token]": NEW_TOKEN,
    }
    assert (await hook(app).post("/hooks/bitrix24/events", data=form)).status_code == 200
    assert await rows(engine, "SELECT app_token_hash FROM bitrix24_installs") == kept


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("token", [APP_TOKEN[A], NEW_TOKEN])
async def test_an_installation_after_a_lost_removal_deletes_what_that_removal_was_about(
    app: FastAPI, net: B24Net, engine: AsyncEngine, token: str
) -> None:
    """The removal never reached us, and the portal installed again, the same version (the same token) or the
    next one: the portal had none of our subscriptions, so what is older than this installation goes. The page
    may open before ONAPPINSTALL is through: that connection is of the new installation and stays."""
    now = int(time.time())
    await install(app, net, ts=now - 86400)
    returning = frame(app)
    await open_app(returning, net, user="1")
    await open_app(frame(app), net, user="2")
    for conn in await connections(engine):
        await opened_at(engine, conn, now - 86000)
        await wrote_at(engine, conn, f"w-{conn[:4]}", now - 80000)

    net.remove(A)
    await open_app(returning, net, user="1")  # the same browser goes on with its connection
    await install(app, net, token=token, ts=now - 5)
    assert len(await connections(engine)) == 1
    assert await kept_rows(engine) == ([], [])
    assert "connections/" in (await returning.get("/ru")).text

    await install(app, net, token=token, ts=now - 5)  # the same event once more changes nothing
    assert len(await connections(engine)) == 1
    net.remove(A)
    await uninstall(app, token=token, ts=now + 1)
    assert await connections(engine) == set()


# --- a removal that comes after the next installation ---
# Bitrix24 stamps an event (``ts``) when the portal raises it, and its queue delivers a removal 4 to 16 minutes
# later; the application token stays the same when the portal installs again (both measured on a live portal).


async def opened_at(engine: AsyncEngine, conn: str, at: int) -> None:
    """Move an opening into the past: the tests do not wait for minutes."""
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE crm_connections SET created_at = to_timestamp(:at),"
                " meta = meta || jsonb_build_object('opened', CAST(:at AS bigint)) WHERE id::text = :id"
            ),
            {"at": at, "id": conn},
        )


async def wrote_at(engine: AsyncEngine, conn: str, record: str, at: int) -> None:
    """A row of the CRM journal and a price rule of this connection, made at ``at``."""
    async with engine.begin() as c:
        await c.execute(
            text(
                "INSERT INTO crm_writes (id, connection_id, owner, crm, action, record_id, created_at)"
                " SELECT gen_random_uuid(), id, owner, crm, 'deal', :r, to_timestamp(:at)"
                " FROM crm_connections WHERE id::text = :id"
            ),
            {"id": conn, "r": record, "at": at},
        )
        await c.execute(
            text(
                "INSERT INTO orders_rules (owner, target, rules, updated_at)"
                " VALUES (:r, 'conn:' || :id, '{}', to_timestamp(:at))"
            ),
            {"id": conn, "r": record, "at": at},
        )


async def connections(engine: AsyncEngine) -> set[str]:
    return {i for (i,) in await rows(engine, "SELECT id::text FROM crm_connections")}


async def kept_rows(engine: AsyncEngine) -> tuple[list[str], list[str]]:
    return (
        [r for (r,) in await rows(engine, "SELECT record_id FROM crm_writes ORDER BY 1")],
        [r for (r,) in await rows(engine, "SELECT owner FROM orders_rules ORDER BY 1")],
    )


@pytest.fixture
async def no_rules(engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM orders_rules"))


@pytest.mark.usefixtures("no_rules")
async def test_a_late_removal_leaves_the_new_installation(
    app: FastAPI, net: B24Net, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    """Removed, installed again, and only then the event of that removal comes. What the removal was about went
    with the new installation; that one stands: its page opens, its connections and what they made stay."""
    now = int(time.time())
    installed, removed, again = now - 900, now - 600, now - 540
    await install(app, net, ts=installed)
    returning, gone, newcomer = frame(app), frame(app), frame(app)
    await open_app(returning, net, user="1")
    await open_app(gone, net, user="2")
    old = await connections(engine)
    for conn in old:
        await opened_at(engine, conn, installed + 30)
        await wrote_at(engine, conn, f"old-{conn[:4]}", installed + 60)

    net.remove(A)
    await install(app, net, ts=again)
    assert await connections(engine) == set()
    assert (await open_app(returning, net, user="1")).status_code == 200
    await open_app(newcomer, net, user="3")
    new = await connections(engine)
    assert len(new) == 2 and not new & old
    for conn in new:
        await wrote_at(engine, conn, f"new-{conn[:4]}", now - 60)
    written = await kept_rows(engine)

    with caplog.at_level("INFO", logger="alnuzum_platform.web.bitrix24"):
        await uninstall(app, ts=removed)
        await uninstall(app, ts=removed)  # and once more
    assert caplog.text.count("a late removal, installation kept") == 2
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == [(MEMBER[A],)]
    assert await connections(engine) == new
    assert await kept_rows(engine) == written
    # the frames of the new installation go on, and the page opens from the portal
    for client in (returning, newcomer):
        assert "connections/" in (await client.get("/ru")).text
    assert (await open_app(frame(app), net)).status_code == 200

    # the removal of the new installation erases everything
    net.remove(A)
    await uninstall(app, ts=now + 1)
    assert await connections(engine) == set()
    assert await kept_rows(engine) == ([], [])
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    assert (await open_app(frame(app), net)).status_code == 409


@pytest.mark.parametrize("sent", ["same second", "soon after", "no time", "junk"])
async def test_a_removal_not_proven_late_erases_everything(
    app: FastAPI, net: B24Net, engine: AsyncEngine, sent: str
) -> None:
    """Only a removal sent before the installation is late. One sent in the same second or with no readable
    time erases everything, as the Market asks. The installation's own event came 30 s after it was sent:
    the removal is compared with the sending, not with the arrival."""
    now = int(time.time())
    await install(app, net, ts=now - 900)
    net.remove(A)
    await install(app, net, ts=now - 30)
    await open_app(frame(app), net)
    times: dict[str, int | str] = {
        "same second": now - 30,
        "soon after": now - 10,
        "no time": "",
        "junk": "9" * 40,
    }
    await uninstall(app, ts=times[sent])
    assert await connections(engine) == set()
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


@pytest.mark.parametrize("second", ["older", "no time"])
async def test_the_last_installation_is_the_one_a_removal_is_compared_with(
    app: FastAPI, net: B24Net, engine: AsyncEngine, second: str
) -> None:
    """An installation event delivered twice, the second time with an older time or with none, does not move
    the installation."""
    now = int(time.time())
    await install(app, net, ts=now - 1200)
    net.remove(A)
    await install(app, net, ts=now - 60)
    await install(app, net, ts=now - 900 if second == "older" else "")
    await open_app(frame(app), net)
    await uninstall(app, ts=now - 300)
    assert len(await connections(engine)) == 1
    assert len(await rows(engine, "SELECT member_id FROM bitrix24_installs")) == 1


async def test_an_installation_from_the_future_does_not_make_its_removal_late(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    now = int(time.time())
    await install(app, net, ts=now + 10**8)
    await open_app(frame(app), net)
    await uninstall(app, ts=now + 5)
    assert await connections(engine) == set()
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


@pytest.mark.parametrize("age", [600, 0, -60])
async def test_a_removal_without_the_portals_token_changes_nothing_whatever_its_time(
    app: FastAPI, net: B24Net, engine: AsyncEngine, age: int
) -> None:
    """Late, current or from the future: a guessed token, another portal's token, another portal's id and no
    token at all erase nothing of either portal, the earlier installation's connections included."""
    now = int(time.time())
    for portal in (A, B):
        await install(app, net, portal, ts=now - 300)
        await open_app(frame(app), net, portal)
    for conn in await connections(engine):
        await opened_at(engine, conn, now - 800)  # what a late removal would take
    before = await connections(engine)
    assert len(before) == 2
    for token, member in (
        ("apptoken-guessed-000000", MEMBER[A]),
        (APP_TOKEN[B], MEMBER[A]),
        (APP_TOKEN[A], MEMBER[B]),
        (APP_TOKEN[A], "c" * 32),
    ):
        await uninstall(app, A, token=token, member=member, ts=now - age)
    bare = {"event": "ONAPPUNINSTALL", "ts": str(now - age), "auth[member_id]": MEMBER[A]}
    for form in (bare, bare | {"auth[application_token]": ""}):
        assert (await hook(app).post("/hooks/bitrix24/events", data=form)).status_code == 200
    assert await connections(engine) == before
    assert len(await rows(engine, "SELECT member_id FROM bitrix24_installs")) == 2


async def test_every_table_of_a_connection_says_when_its_row_was_made(engine: AsyncEngine) -> None:
    """A late removal tells the earlier installation's rows by that time: a table without one would lose its
    new rows too."""
    named = "SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema()"
    dated = {t for (t,) in await rows(engine, f"{named} AND column_name IN ('created_at', 'updated_at')")}
    tables = {t for (t,) in await rows(engine, f"{named} AND column_name = 'connection_id'")}
    assert len(tables) >= 9
    assert tables | {"orders_rules", "mail_rules"} <= dated


async def test_removal_deletes_the_rules_solutions_keep_by_connection(
    make: Callable[..., FastAPI],  # noqa: F811
    net: B24Net,
    engine: AsyncEngine,
    migrated: str,
) -> None:
    """Solutions that key their rows by a connection in a column of their own declare it (``connection_refs``),
    and the removal deletes those rows too: order-to-deal keys its rules ``conn:<id>``, mail-triage ``<id>``."""
    from fastapi import APIRouter

    from alnuzum_platform.api import WEB, create_app
    from alnuzum_platform.store import ConnectionRef

    from .test_web import settings

    solution = Solution(
        slug="rules-probe",
        titles={"ru": "Проба", "en": "Probe"},
        templates=WEB / "templates",
        static=WEB / "static",
        texts=lambda lang: {},
        router=lambda kit: APIRouter(),
        connection_refs=(
            ConnectionRef("orders_rules", "target", "conn:{id}"),
            ConnectionRef("mail_rules", "target"),
        ),
    )
    built = create_app(
        settings(migrated, bitrix24_client_id=CLIENT_ID, bitrix24_client_secret=CLIENT_SECRET),
        transport=httpx.MockTransport(net.handler),
        solutions=[solution],
    )
    await make.start(built)  # type: ignore[attr-defined]
    try:
        await install(built, net)
        await open_app(frame(built), net)
        ((conn, owner),) = await rows(engine, "SELECT id::text, owner FROM crm_connections")
        async with engine.begin() as c:
            for table, target in (
                ("orders_rules", f"conn:{conn}"),
                ("mail_rules", conn),
                ("mail_rules", "demo:kommo"),
            ):
                await c.execute(
                    text(f"INSERT INTO {table} (owner, target, rules) VALUES (:o, :t, '{{}}')"),  # noqa: S608
                    {"o": owner, "t": target},
                )
        await uninstall(built, A)
        left = await rows(engine, "SELECT target FROM orders_rules UNION ALL SELECT target FROM mail_rules")
        assert left == [("demo:kommo",)]  # only what was never the portal's
    finally:
        async with engine.begin() as c:
            await c.execute(text("DELETE FROM bitrix24_installs"))
            await c.execute(text("DELETE FROM orders_rules"))
            await c.execute(text("DELETE FROM mail_rules"))


async def test_the_policy_says_what_the_removal_and_the_rules_really_do(app: FastAPI) -> None:
    ru = (await hook(app).get("/ru/legal/privacy")).text
    en = (await hook(app).get("/en/legal/privacy")).text
    # a removed application leaves no record behind; the letter rules go with an inactive connection
    assert (
        "удаляются, когда подключение отключено" in ru and "deleted once the connection is disconnected" in en
    )
    assert "правила цен" in ru and "price rules" in en
    assert "правила разбора писем, которые вы задали для своей CRM, хранятся без срока" not in ru
    assert "letter routing rules you set for your CRM are kept without a time limit" not in en


# --- the page inside the portal ---


async def test_opening_gives_the_frame_its_session_and_only_that_portal_may_frame_it(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    await install(app, net)
    client = frame(app)
    resp = await open_app(client, net)
    assert resp.status_code == 200, resp.text[:300]
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("__Host-an_fsid=")
    for part in ("Secure", "HttpOnly", "Partitioned", "SameSite=none", "Path=/"):
        assert part.lower() in cookie.lower()
    assert "__Host-an_sid" not in cookie  # the top-level cookie is never set from the frame
    assert f"frame-ancestors https://{A};" in resp.headers["content-security-policy"]
    assert "x-frame-options" not in resp.headers
    assert A in resp.text
    (conn_id, account, status, secret), *_ = await rows(
        engine, "SELECT id, account, status, secret FROM crm_connections"
    )
    assert (account, status) == (MEMBER[A], "active")
    assert b"AT-" not in bytes(secret) and b"RT-" not in bytes(secret)
    # the frame's next pages: the same session, the portal's connection, framed by that portal only
    home = await client.get("/ru")
    assert f"/ru/connections/{conn_id}" in home.text
    assert f"frame-ancestors https://{A};" in home.headers["content-security-policy"]
    assert "__Host-an_fsid=" in home.headers.get("set-cookie", "")


async def test_inside_the_frame_the_home_offers_no_sign_in_of_another_crm(app: FastAPI, net: B24Net) -> None:
    """The consent windows of amoCRM, Kommo and Zoho refuse a frame: inside the portal the home page shows
    the portal's connection and a link to a tab of its own instead of the forms of other CRMs."""
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    home = await client.get("/ru/connect/amocrm")
    assert home.status_code == 200
    assert "data-frame" in home.text and A in home.text
    for crm in ("amocrm", "kommo", "zoho"):
        assert f"/ru/connect/{crm}/start" not in home.text
    assert 'action="/ru/connect/' not in home.text
    assert "/ru/connections/" in home.text
    top = await client.get("/ru/connect/amocrm", headers={"sec-fetch-dest": "document"})
    assert "data-frame" not in top.text


async def test_a_top_level_page_never_takes_the_frame_cookie(app: FastAPI, net: B24Net) -> None:
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    page = await client.get("/ru", headers={"sec-fetch-dest": "document"})
    assert "/ru/connections/" not in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"


async def test_a_forged_frame_cookie_is_no_session(app: FastAPI, net: B24Net) -> None:
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    value = client.cookies["__Host-an_fsid"]
    sid, _, sig = value.split("!")
    forged = frame(app)
    forged.cookies.set(
        "__Host-an_fsid", f"{sid}!{B}!{sig}", domain="apps.test"
    )  # another portal, same signature
    page = await forged.get("/ru")
    assert "/ru/connections/" not in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert Sessions(SESSION_SECRET, secure=True).verify_frame(f"{sid}!{B}!{sig}") is None


@pytest.mark.parametrize(
    ("kw", "status"),
    [
        ({"domain": "evil.example.com"}, 403),
        ({"domain": "127.0.0.1"}, 403),
        ({"domain": B}, 403),  # a token of A named as B
        ({"member": MEMBER[B]}, 403),
        ({"headers": {"origin": "https://evil.example.com"}}, 403),
        ({"headers": {"sec-fetch-dest": "document"}}, 403),
    ],
)
async def test_an_opening_that_does_not_prove_its_portal_is_refused(
    app: FastAPI, net: B24Net, engine: AsyncEngine, kw: dict[str, Any], status: int
) -> None:
    await install(app, net)
    sent = len(net.requests)
    resp = await open_app(frame(app), net, A, **kw)
    assert resp.status_code == status
    assert "__Host-an_fsid" not in resp.headers.get("set-cookie", "")
    assert await rows(engine, "SELECT id FROM crm_connections") == []
    # a DOMAIN outside the cloud never reaches the network; nothing ever goes to a host the request named
    hosts = {r.url.host for r in net.requests[sent:]}
    assert hosts <= {"oauth.bitrix24.tech"}
    if kw.get("domain") in ("evil.example.com", "127.0.0.1") or "headers" in kw:
        assert hosts == set()


async def test_an_opening_without_a_token_or_installation_or_keys(
    app: FastAPI,
    net: B24Net,
    make: Callable[..., FastAPI],  # noqa: F811
) -> None:
    client = frame(app)
    assert (await open_app(client, net)).status_code == 409  # not installed
    resp = await client.post(
        f"/b24/app?DOMAIN={A}", data={"member_id": MEMBER[A]}, headers={"origin": f"https://{A}"}
    )
    assert resp.status_code == 403
    about = await hook(app).get("/b24/app")
    assert about.status_code == 200 and "Маркета" in about.text
    off = make()  # no client id and secret: the application is off
    await make.start(off)  # type: ignore[attr-defined]
    assert (await open_app(frame(off), net)).status_code == 503


async def test_a_frame_session_holds_one_portal_and_one_person(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    await install(app, net, A)
    await install(app, net, B)
    client = frame(app)  # one browser: the partition of all *.bitrix24.* portals is shared
    await open_app(client, net, A, user="1")
    first = client.cookies["__Host-an_fsid"]
    await open_app(client, net, A, user="1")
    assert client.cookies["__Host-an_fsid"] == first  # the same portal and user: the same session
    assert (
        len(await rows(engine, "SELECT id FROM crm_connections WHERE status = 'active'")) == 1
    )  # renewed in place
    await open_app(client, net, A, user="2")
    second = client.cookies["__Host-an_fsid"]
    assert second != first  # another employee of the same portal gets a session of their own
    await open_app(client, net, B, user="1")
    third = client.cookies["__Host-an_fsid"]
    assert third.split("!")[1] == B
    home = await client.get("/ru")
    owners = {o for (o,) in await rows(engine, "SELECT DISTINCT owner FROM crm_connections")}
    assert len(owners) == 3
    shown = set(re.findall(r"/ru/connections/([0-9a-f-]{36})", home.text))
    mine = await rows(engine, f"SELECT id::text FROM crm_connections WHERE account = '{MEMBER[B]}'")  # noqa: S608
    assert shown == {mine[0][0]}  # B's frame sees B's connection only


async def test_a_new_route_without_a_session_is_refused(app: FastAPI, net: B24Net) -> None:
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    home = await client.get("/ru")
    conn = re.findall(r"/ru/connections/([0-9a-f-]{36})", home.text)[0]
    stranger = hook(app)
    assert (await stranger.get(f"/ru/connections/{conn}")).status_code == 401
    other = Browser(app)
    await other.http.get("/ru")
    assert (await other.http.get(f"/ru/connections/{conn}")).status_code == 404


async def test_the_solutions_open_inside_the_frame_and_say_so_when_cookies_are_blocked(
    make: Callable[..., FastAPI],  # noqa: F811
    net: B24Net,
    engine: AsyncEngine,
    migrated: str,
) -> None:
    from fastapi import APIRouter

    from alnuzum_platform.api import WEB

    solution = Solution(
        slug="demo-solution",
        titles={"ru": "Проба", "en": "Probe"},
        templates=WEB / "templates",
        static=WEB / "static",
        texts=lambda lang: {},
        router=lambda kit: APIRouter(),
    )
    from alnuzum_platform.api import create_app

    from .test_web import settings

    built = create_app(
        settings(migrated, bitrix24_client_id=CLIENT_ID, bitrix24_client_secret=CLIENT_SECRET),
        transport=httpx.MockTransport(net.handler),
        solutions=[solution],
    )
    await make.start(built)  # type: ignore[attr-defined]
    try:
        await install(built, net)
        client = frame(built)
        page = await open_app(client, net)
        assert "/b24/go/ru/demo-solution" in page.text
        go = await client.get("/b24/go/ru/demo-solution")
        assert (go.status_code, go.headers["location"]) == (303, "/ru/demo-solution")
        blocked = frame(built)  # a browser that kept no cookie in the frame
        nocookie = await blocked.get("/b24/go/ru/demo-solution")
        assert nocookie.status_code == 200 and 'target="_blank"' in nocookie.text
        assert (await client.get("/b24/go/ru/nope")).status_code == 404
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM bitrix24_installs"))


def chosen(page: str) -> list[str]:
    """The targets ("where to write") a page opens with: the checked radio buttons."""
    return [
        value
        for value, rest in re.findall(r'<input type="radio" name="target" value="([^"]+)"([^>]*)>', page)
        if " checked" in rest
    ]


@pytest.mark.parametrize("slug", ["orders", "voice", "contracts", "mail", "winback"])
async def test_inside_the_frame_the_portal_itself_is_the_default_target(
    app: FastAPI, net: B24Net, engine: AsyncEngine, slug: str
) -> None:
    """Opened from a portal, a solution writes to that portal unless the person picks a demo account; outside
    a portal the first demo account stays the default, with an own Bitrix24 connected too."""
    app.state.orders_demo = {"amocrm": uuid.uuid4(), "bitrix24": uuid.uuid4()}
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    (conn,) = await connections(engine)
    inside = await client.get(f"/ru/{slug}")
    assert inside.status_code == 200
    assert 'value="demo:amocrm"' in inside.text  # the demo accounts are still offered
    assert chosen(inside.text) == [f"conn:{conn}"]

    browser = Browser(app)
    assert chosen((await browser.http.get(f"/ru/{slug}")).text) == ["demo:amocrm"]
    await browser.connect_bitrix24(WEBHOOK)
    own = (await browser.http.get(f"/ru/{slug}")).text
    assert 'value="conn:' in own and chosen(own) == ["demo:amocrm"]


async def test_a_target_the_person_picked_in_the_frame_stays_after_an_error(
    app: FastAPI, net: B24Net
) -> None:
    from alnuzum_platform.store import ConnectionStore

    store: ConnectionStore = app.state.store
    from alnuzum_crm.types import CrmKind

    demo = await store.put("demo", CrmKind.BITRIX24, WEBHOOK, {"webhook_url": WEBHOOK}, account="demo")
    app.state.orders_demo = {"bitrix24": demo.id}
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    csrf = re.findall(r'name="csrf" value="([^"]+)"', (await client.get("/ru/orders")).text)[0]
    again = await client.post(
        "/ru/orders",
        data={"csrf": csrf, "target": "demo:bitrix24", "text": ""},
        headers={"origin": ORIGIN},
    )
    assert again.status_code == 400
    assert chosen(again.text) == ["demo:bitrix24"]


# --- writing with the user's tokens, refreshing them, the sweep ---


async def test_the_check_writes_with_the_users_token_and_refreshes_it(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    await install(app, net)
    client = frame(app)
    await open_app(client, net)
    home = await client.get("/ru")
    conn = re.findall(r"/ru/connections/([0-9a-f-]{36})", home.text)[0]
    page = await client.get(f"/ru/connections/{conn}")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert csrf
    resp = await client.post(
        f"/ru/connections/{conn}/check", data={"csrf": csrf.group(1)}, headers={"origin": ORIGIN}
    )
    assert resp.status_code == 303 and "?n=" not in resp.headers["location"], resp.headers.get("location")
    adds = [r for r in net.requests if r.url.path == "/rest/crm.deal.add.json"]
    assert adds and adds[-1].url.host == A and "auth" in json.loads(adds[-1].content)
    assert (await rows(engine, "SELECT ok, record_id FROM crm_writes")) == [(True, "501")]
    # an access token the portal calls expired is refreshed at the token server and stored
    before = len([r for r in net.requests if r.url.host == "oauth.bitrix24.tech"])
    net.expired.update(net.access)
    checked, lost = await sweep(app.state.store, app.state.connectors)
    assert (checked, lost) == (1, 0)
    refreshes = [r for r in net.requests if r.url.host == "oauth.bitrix24.tech"]
    assert len(refreshes) == before + 1
    assert parse_qs(str(refreshes[-1].url.query))["client_id"] == [CLIENT_ID]
    net.requests.clear()
    assert (await sweep(app.state.store, app.state.connectors)) == (1, 0)
    assert {r.url.host for r in net.requests} == {A}  # the fresh token was kept: no second refresh


async def test_a_refresh_that_names_another_portal_turns_the_connection_to_reconnect(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    await install(app, net)
    await open_app(frame(app), net)
    for token, (_, user) in list(net.grants.items()):
        net.grants[token] = (B, user)  # the token server now names B for A's refresh token
    net.expired.update(net.access)
    checked, lost = await sweep(app.state.store, app.state.connectors)
    assert (checked, lost) == (1, 1)
    assert (await rows(engine, "SELECT status FROM crm_connections")) == [("reauth_required",)]


# --- documents ---


@pytest.mark.parametrize(
    "path",
    [
        "/ru/legal/privacy",
        "/en/legal/privacy",
        "/ru/legal/license",
        "/en/legal/license",
        "/ru/support",
        "/en/support",
    ],
)
async def test_documents_open_without_a_session(app: FastAPI, path: str) -> None:
    resp = await hook(app).get(path)
    assert resp.status_code == 200
    assert "311190614" in resp.text and "QUASAR79" in resp.text
    for link in ("/legal/privacy", "/legal/license", "/support"):
        assert f'href="/{path[1:3]}{link}"' in resp.text  # the footer of every page


@pytest.mark.parametrize("path", ["/ru/legal/privacy", "/en/legal/license", "/ru/support"])
async def test_documents_answer_head_as_the_market_checks_them(app: FastAPI, path: str) -> None:
    """The Bitrix24 Market checks the support, license and privacy links of a card with HEAD (200, 301 or
    302): 405 there stops the card at submission."""
    resp = await hook(app).head(path)
    assert resp.status_code == 200
    assert resp.content == b""
    assert (await hook(app).head("/ru/legal/cookies")).status_code == 404


async def test_unknown_document_is_404(app: FastAPI) -> None:
    assert (await hook(app).get("/ru/legal/cookies")).status_code == 404
    assert (await hook(app).get("/de/support")).status_code == 404
