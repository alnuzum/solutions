"""Our Bitrix24 Market application on the platform: installation, the page inside the portal, removal, and who
may do what. The token server and the portals are an ``httpx.MockTransport``; the database is real."""

import asyncio
import contextlib
import json
import logging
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
from alnuzum_platform.api import sweep, sweep_forever
from alnuzum_platform.solutions import Solution, discover
from alnuzum_platform.web import bitrix24_app
from alnuzum_platform.web.security import Sessions

from .test_web import ORIGIN, SESSION_SECRET, WEBHOOK, Browser, Net, make, rows  # noqa: F401  (fixture)

CLIENT_ID, CLIENT_SECRET = "app.6000aaaa.1111", "b24-client-secret-for-tests"
A, B = "acme.bitrix24.kz", "other.bitrix24.ru"
MEMBER = {A: "a" * 32, B: "b" * 32}
APP_TOKEN = {A: "apptoken-acme-0123456789", B: "apptoken-other-0123456789"}


# apidocs.bitrix24.ru/settings/app-uninstallation.html: the answer to a call with an old token
NOT_FOUND = {"error": "APPLICATION_NOT_FOUND", "error_description": "Application not found"}
# github.com/bitrix24/b24pysdk, errors: the same when the portal has to ask the token server about the token
NOT_INSTALLED = {"error": "ERROR_OAUTH", "error_description": "Application not installed"}


class B24Net(Net):
    """Net plus the token server of Bitrix24 applications and the REST of the portals."""

    def __init__(self) -> None:
        super().__init__()
        # refresh token -> (portal, user) it was issued for; each refresh hands out the next one
        self.grants: dict[str, tuple[str, str]] = {}
        self.bound: list[dict[str, Any]] = []
        self.n = 0
        self.portals = {A, B}
        self.endpoint: dict[str, str] = {}  # what the token server names instead of https://<portal>/rest/
        self.access: list[str] = []  # access tokens handed out
        self.expired: set[str] = set()  # ones the portals call expired
        self.bind_fails = False  # event.bind refused by the portal
        self.bind_lost = False  # the portal subscribed us, and its answer did not come
        self.user_of: dict[str, str] = {}  # access token -> its user
        self.admins = {"1"}  # users the portals call their administrators
        # the application's subscriptions in each portal: an update of the application keeps them, only its
        # removal deletes them (apidocs.bitrix24.ru/settings/app-update.html)
        self.handlers: set[tuple[str, str, str]] = set()
        self.away: set[str] = set()  # portals that removed the application
        # what a portal without the application answers a token of it, and the token server a refresh of one
        self.portal_away = httpx.Response(401, json=NOT_FOUND)
        self.server_away = httpx.Response(400, json={"error": "invalid_grant"})
        # an answer of a portal or of the token server that stands for everything it does
        self.portal_says: Callable[[httpx.Request], httpx.Response] | None = None
        self.server_says: Callable[[httpx.Request], httpx.Response] | None = None

    def remove(self, portal: str = A) -> None:
        """The portal removes the application: its subscriptions go and every token of it dies."""
        self.away.add(portal)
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
            if self.server_says is not None:
                return self.server_says(request)
            q = request.url.params
            if any(q.get("refresh_token", "").endswith(portal) for portal in self.away):
                return self.server_away
            if q.get("client_id") != CLIENT_ID or q.get("client_secret") != CLIENT_SECRET:
                return httpx.Response(400, json={"error": "wrong_client"})
            found = self.grants.pop(q.get("refresh_token", ""), None)
            if found is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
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
                    "client_endpoint": self.endpoint.get(portal, f"https://{portal}/rest/"),
                    "scope": "crm,catalog,user_brief",
                },
            )
        if host in self.portals and self.portal_says is not None:
            self.requests.append(request)
            return self.portal_says(request)
        if host in self.away and path.startswith("/rest/") and "auth" in json.loads(request.content or b"{}"):
            self.requests.append(request)
            return self.portal_away
        if host in self.portals and path == "/rest/event.bind.json":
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
            if self.bind_lost:
                raise httpx.ReadTimeout("no answer")
            self.bound.append(body)
            return httpx.Response(200, json={"result": True})
        if host in self.portals and request.url.path.startswith("/rest/") and path.endswith(".json"):
            auth = json.loads(request.content or b"{}").get("auth")
            if auth is not None and auth in self.expired:
                self.requests.append(request)
                return httpx.Response(401, json={"error": "expired_token", "error_description": "expired"})
        if host in self.portals and path == "/rest/event.get.json":
            self.requests.append(request)
            subscriptions = [
                {"event": e, "handler": h, "auth_type": "0", "offline": 0}
                for at, e, h in sorted(self.handlers)
                if at == host
            ]
            return httpx.Response(200, json={"result": subscriptions, "total": len(subscriptions)})
        if host in self.portals and path == "/rest/app.info.json":
            self.requests.append(request)
            return httpx.Response(200, json={"result": {"INSTALLED": True, "VERSION": 1}})
        if host in self.portals and path == "/rest/user.admin.json":
            self.requests.append(request)
            auth = json.loads(request.content or b"{}").get("auth", "")
            return httpx.Response(200, json={"result": self.user_of.get(auth) in self.admins})
        if host in self.portals and path.endswith("/crm.deal.list.json"):
            self.requests.append(request)
            return httpx.Response(200, json={"result": [], "total": 0})
        if host in self.portals and path == "/rest/crm.deal.add.json":
            self.requests.append(request)
            return httpx.Response(200, json={"result": 501})
        if host in self.portals and path == "/rest/crm.currency.base.get.json":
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
    monkeypatch.setattr(bitrix24, "shared_limiter", lambda key, rate, **_: RateLimiter(1000))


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
    net.away.discard(portal)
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


async def uninstall(  # the event alone: whoever posts it, whatever the portal has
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


async def removed(app: FastAPI, net: B24Net, portal: str = A, **kw: Any) -> None:
    """The portal removes the application, and its event comes."""
    net.remove(portal)
    await uninstall(app, portal, **kw)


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


@pytest.mark.parametrize("case", ["foreign client", "no app token"])
async def test_an_installation_that_does_not_prove_its_portal_is_ignored(
    app: FastAPI, net: B24Net, engine: AsyncEngine, case: str
) -> None:
    form = {
        "event": "ONAPPINSTALL",
        "auth[refresh_token]": "RT-made-up" if case == "foreign client" else net.issue(A),
        "auth[member_id]": MEMBER[A],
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
        ("DOMAIN=b24.internal", good, {}),
        ("DOMAIN=10.0.0.1", good, {}),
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
    ):
        step = await frame(app).post(url, data=form)
        assert (
            step.status_code == 403
            and "installFinish" not in step.text
            and "script-src" not in (step.headers["content-security-policy"])
        )
    # a good token shown under the address of somebody else's server
    foreign = await frame(app).post("/hooks/bitrix24/events?DOMAIN=evil.example.com", data=good)
    assert foreign.status_code == 403 and "installFinish" not in foreign.text
    assert net.bound == [] and {r.url.host for r in net.requests} == {"oauth.bitrix24.tech"}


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
    await removed(app, net, A)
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
    await removed(app, net, A)  # the portal's own removal still erases everything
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
    await removed(app, net, ts=now + 1)
    assert await connections(engine) == before
    await uninstall(app, token=NEW_TOKEN, ts=now + 1)
    assert await connections(engine) == set()
    assert await kept_rows(engine) == ([], [])
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


@pytest.mark.parametrize("who", ["not an administrator", "dead token"])
async def test_an_update_event_that_does_not_prove_its_portal_changes_no_token(
    app: FastAPI, net: B24Net, engine: AsyncEngine, who: str
) -> None:
    await install(app, net)
    kept = await rows(engine, "SELECT app_token_hash FROM bitrix24_installs")
    refresh = {
        "not an administrator": net.issue(A, "2"),
        "dead token": "RT-dead",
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
    net.away.discard(A)
    await open_app(returning, net, user="1")  # the same browser goes on with its connection
    await install(app, net, token=token, ts=now - 5)
    assert len(await connections(engine)) == 1
    assert await kept_rows(engine) == ([], [])
    assert "connections/" in (await returning.get("/ru")).text

    await install(app, net, token=token, ts=now - 5)  # the same event once more changes nothing
    assert len(await connections(engine)) == 1
    await removed(app, net, token=token, ts=now + 1)
    assert await connections(engine) == set()


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("failure", ["our database", "the portal's answer lost"])
async def test_an_installation_that_failed_halfway_still_deletes_the_older_one(
    app: FastAPI, net: B24Net, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """The portal subscribed us, and then something broke. When it installs again (or its event comes again)
    it has the subscription, as an updated portal does: what is older must not depend on that answer."""
    now = int(time.time())
    await two_people(app, net, engine, now - 86400)
    for conn in await connections(engine):
        await opened_at(engine, conn, now - 86000)
    net.remove(A)
    with monkeypatch.context() as broken:
        if failure == "our database":

            async def down(*args: Any, **kw: Any) -> int:
                raise OSError("the database is away")

            broken.setattr(app.state.store, "record_install", down)
        else:
            net.bind_lost = True
        with contextlib.suppress(OSError):
            await install(app, net, token=NEW_TOKEN, ts=now - 60)
    net.bind_lost = False
    assert (A, "ONAPPUNINSTALL", f"{ORIGIN}/hooks/bitrix24/events") in net.handlers
    assert await connections(engine) == set()
    await install(app, net, token=NEW_TOKEN, ts=now - 30)
    client = frame(app)
    assert (await open_app(client, net)).status_code == 200
    assert len(await connections(engine)) == 1
    assert await kept_rows(engine) == ([], [])


@pytest.mark.parametrize("event", ["ONAPPINSTALL", "ONAPPUPDATE"])
@pytest.mark.parametrize("when", ["before the update", "no time"])
async def test_an_event_that_comes_late_does_not_bring_the_old_token_back(
    app: FastAPI, net: B24Net, engine: AsyncEngine, event: str, when: str
) -> None:
    """The queue of the cloud keeps no order: with the old token back, the portal's removal is refused."""
    now = int(time.time())
    await install(app, net, ts=now - 900)
    await open_app(frame(app), net)
    await install(app, net, token=NEW_TOKEN, ts=now - 60, event="ONAPPUPDATE")
    kept = await rows(engine, "SELECT * FROM bitrix24_installs")
    await install(app, net, ts=now - 600 if when == "before the update" else "", event=event)
    assert await rows(engine, "SELECT * FROM bitrix24_installs") == kept
    await removed(app, net, token=NEW_TOKEN, ts=now)
    assert await everything(engine) == (set(), ([], []), [], [])


# --- a removal that comes after the next installation ---
# values of ts that are not the time of an event
NO_TIME = {
    "zero": "0",
    "negative": "-1",
    "1970": "86400",
    "year 2286": "9999999999",
    "too long": "9" * 40,
    "fraction": "1798021850.5",
    "exponent": "1e9",
    "other digits": "١٢٣٤٥",
    "word": "now",
    "with a NUL": "1\x00",
}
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
    installed, gone_at, again = now - 900, now - 600, now - 540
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
        await uninstall(app, ts=gone_at)
        await uninstall(app, ts=gone_at)  # and once more
    assert caplog.text.count("a late removal, installation kept") == 2
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == [(MEMBER[A],)]
    assert await connections(engine) == new
    assert await kept_rows(engine) == written
    # the frames of the new installation go on, and the page opens from the portal
    for client in (returning, newcomer):
        assert "connections/" in (await client.get("/ru")).text
    assert (await open_app(frame(app), net)).status_code == 200

    # the removal of the new installation erases everything
    await removed(app, net, ts=now + 1)
    assert await connections(engine) == set()
    assert await kept_rows(engine) == ([], [])
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    net.away.discard(A)
    assert (await open_app(frame(app), net)).status_code == 409


@pytest.mark.parametrize("sent", ["same second", "soon after", "no time", *NO_TIME])
async def test_a_removal_not_proven_late_erases_everything(
    app: FastAPI, net: B24Net, engine: AsyncEngine, sent: str
) -> None:
    """Only a removal sent before the installation is late. One sent in the same second or with a time no event
    could have erases everything, as the Market asks. The installation's own event came 30 s after it was sent:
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
        **NO_TIME,
    }
    await removed(app, net, ts=times[sent])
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
    await removed(app, net, ts=now + 5)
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


# --- whose word a removal is ---
# Any employee can learn the application token: they subscribe to an event of the portal with their own token of
# the application (event.bind, "any user"), and the event brings it. So an ONAPPUNINSTALL with the right token
# is a reason to ask the portal, not a proof; the portal's own answer to a key of a connection is one.


async def everything(engine: AsyncEngine) -> tuple[Any, ...]:
    return (
        await connections(engine),
        await kept_rows(engine),
        await rows(engine, "SELECT * FROM bitrix24_installs ORDER BY member_id"),
        await rows(engine, "SELECT id, status FROM crm_connections ORDER BY id"),
    )


async def two_people(app: FastAPI, net: B24Net, engine: AsyncEngine, installed: int) -> None:
    """A portal in use: two employees, each with a journal row and a rule."""
    await install(app, net, ts=installed)
    for user in ("1", "2"):
        await open_app(frame(app), net, user=user)
    for conn in await connections(engine):
        await wrote_at(engine, conn, f"w-{conn[:4]}", installed + 60)


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("when", ["now", "no time", "before the update", "before the installation"])
async def test_a_forged_removal_of_a_portal_that_has_the_application_erases_nothing(
    app: FastAPI, net: B24Net, engine: AsyncEngine, when: str
) -> None:
    now = int(time.time())
    await two_people(app, net, engine, now - 3600)
    await install(app, net, token=NEW_TOKEN, ts=now - 600)  # updated since
    before = await everything(engine)
    times: dict[str, int | str] = {
        "now": now,
        "no time": "",
        "before the update": now - 601,
        "before the installation": now - 3601,
    }
    await uninstall(app, token=NEW_TOKEN, ts=times[when])
    assert await everything(engine) == before
    assert (await open_app(frame(app), net)).status_code == 200
    # the portal's own removal erases everything
    await removed(app, net, token=NEW_TOKEN, ts=now + 1)
    assert await everything(engine) == (set(), ([], []), [], [])


def _down(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


def says(status: int, body: Any) -> Callable[[httpx.Request], httpx.Response]:
    kind = {"text": body} if isinstance(body, str) else {"json": body}
    return lambda request: httpx.Response(status, **kind)


UNCLEAR = {
    "no connection": _down,
    "502 of a proxy": says(502, "<html>bad gateway</html>"),
    "internal error": says(500, {"error": "INTERNAL_SERVER_ERROR", "error_description": "x"}),
    "over the limit": says(503, {"error": "QUERY_LIMIT_EXCEEDED", "error_description": "Too many requests"}),
    "a page instead of JSON": says(404, "<html>not found</html>"),
    "plan without REST": says(401, {"error": "ACCESS_DENIED", "error_description": "REST is available only"}),
    "site closed": says(403, {"error": "PORTAL_DELETED", "error_description": "Portal was deleted"}),
}


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("answer", list(UNCLEAR))
async def test_a_removal_the_portal_does_not_confirm_waits_for_the_sweep(
    app: FastAPI, net: B24Net, engine: AsyncEngine, answer: str
) -> None:
    """A failure of the network or of a server is not a removal, neither for the event nor for the sweep; once
    the portal answers, the sweep finishes what the event could not."""
    now = int(time.time())
    await two_people(app, net, engine, now - 900)
    conns, kept, installs, _ = await everything(engine)
    net.remove(A)
    net.portal_says = net.server_says = UNCLEAR[answer]
    await uninstall(app, ts=now)
    await sweep(app.state.store, app.state.connectors)
    assert (await everything(engine))[:3] == (conns, kept, installs)
    net.portal_says = net.server_says = None
    await sweep(app.state.store, app.state.connectors, app.state.connection_refs)
    assert await everything(engine) == (set(), ([], []), [], [])


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("keys", ["refused by the token server", "do not open"])
async def test_keys_that_do_not_work_are_not_no_keys(
    app: FastAPI, net: B24Net, engine: AsyncEngine, keys: str
) -> None:
    """A removal nobody can confirm because of our own trouble with a key erases nothing."""
    now = int(time.time())
    await two_people(app, net, engine, now - 900)
    conns, kept, installs, _ = await everything(engine)
    if keys == "do not open":
        async with engine.begin() as c:
            await c.execute(text("UPDATE crm_connections SET secret = 'x'::bytea"))
    else:
        net.expired.update(net.access)
        net.grants = {}
    await uninstall(app, ts=now)
    await bitrix24_app.sweep_portals(app.state.store, app.state.connectors, app.state.connection_refs)
    assert (await everything(engine))[:3] == (conns, kept, installs)


async def later(engine: AsyncEngine, days: float) -> None:
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE bitrix24_installs SET removed_at = removed_at - make_interval(secs => :s)"),
            {"s": days * 86400},
        )


async def test_a_lost_removal_is_found_with_a_key_that_is_due_in_the_same_round(
    app: FastAPI,
    net: B24Net,
    engine: AsyncEngine,
) -> None:
    """The last key goes after the portal was asked with it: without a key nobody would find the removal."""
    await install(app, net)
    await open_app(frame(app), net)
    net.remove()
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE crm_connections SET seen_at = now() - interval '31 days'"))
    task = asyncio.create_task(sweep_forever(app, 0))
    try:
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not await rows(engine, "SELECT id FROM crm_connections WHERE secret IS NOT NULL"):
                break
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == []
    assert await rows(engine, "SELECT id FROM crm_connections") == []


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize("keys", ["nobody opened it", "disconnected", "expired"])
@pytest.mark.parametrize("real", [True, False], ids=["real", "forged"])
async def test_a_removal_of_a_portal_without_a_key_to_ask_with(
    app: FastAPI, net: B24Net, engine: AsyncEngine, keys: str, real: bool
) -> None:
    """The application token is the only proof then. What the connections left goes at once: a disconnected
    one never comes back. The installation waits: a portal that has the application still opens it, and one
    that opened it is asked again."""
    now = int(time.time())
    store, sweeper = app.state.store, (app.state.store, app.state.connectors, app.state.connection_refs)
    if keys == "nobody opened it":
        await install(app, net, ts=now - 900)
    else:
        await two_people(app, net, engine, now - 900)
        if keys == "disconnected":
            for conn, owner in await rows(engine, "SELECT id, owner FROM crm_connections"):
                await store.disable(conn, owner)
        else:
            await store.expire_unseen(0)
    if real:
        net.remove(A)
    await uninstall(app, ts=now)
    assert await connections(engine) == set()
    assert await kept_rows(engine) == ([], [])
    await later(engine, 6)
    await sweep(*sweeper)
    assert len(await rows(engine, "SELECT member_id FROM bitrix24_installs")) == 1
    if real:
        await later(engine, 1.1)
        await sweep(*sweeper)
        assert await everything(engine) == (set(), ([], []), [], [])
        return
    client = frame(app)
    assert (await open_app(client, net)).status_code == 200  # as if nothing happened
    await later(engine, 30)
    await sweep(*sweeper)
    assert await rows(engine, "SELECT removed_at FROM bitrix24_installs") == [(None,)]
    assert "connections/" in (await client.get("/ru")).text
    await removed(app, net, ts=now + 1)
    assert await everything(engine) == (set(), ([], []), [], [])


async def test_an_installation_takes_the_mark_of_a_removal_away(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    now = int(time.time())
    await install(app, net, ts=now - 900)
    await uninstall(app, ts=now - 600)
    assert await rows(engine, "SELECT removed_at IS NULL FROM bitrix24_installs") == [(False,)]
    await install(app, net, token=NEW_TOKEN, ts=now, event="ONAPPUPDATE")
    assert await rows(engine, "SELECT removed_at IS NULL FROM bitrix24_installs") == [(True,)]


@pytest.mark.parametrize("reinstallation", ["its event is on the way", "its event was lost"])
async def test_a_removal_that_overtakes_the_next_installation_leaves_it(
    app: FastAPI, net: B24Net, engine: AsyncEngine, reinstallation: str
) -> None:
    """Removed, installed again and opened, and the removal comes before the new ONAPPINSTALL: by its time it is
    no late one, but the portal has the application."""
    now = int(time.time())
    await install(app, net, ts=now - 900)
    net.remove(A)
    net.away.discard(A)
    client = frame(app)
    assert (await open_app(client, net)).status_code == 200
    await uninstall(app, ts=now - 600)
    if reinstallation == "its event is on the way":
        await install(app, net, ts=now - 540)
    assert len(await connections(engine)) == 1
    assert "connections/" in (await client.get("/ru")).text
    assert (await open_app(frame(app), net)).status_code == 200


async def test_an_installation_during_the_check_of_a_removal_stands(
    app: FastAPI, net: B24Net, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The portal answers "not here", and before we erase it installs the application again and opens it."""
    now = int(time.time())
    await install(app, net, ts=now - 900)
    await open_app(frame(app), net)
    net.remove(A)
    again = frame(app)
    real = app.state.store.forget_portal

    async def slow(*args: Any, **kw: Any) -> int | None:
        await install(app, net, ts=now)
        await open_app(again, net)
        erased: int | None = await real(*args, **kw)
        return erased

    monkeypatch.setattr(app.state.store, "forget_portal", slow)
    await uninstall(app, ts=now - 1)
    assert len(await rows(engine, "SELECT member_id FROM bitrix24_installs")) == 1
    assert "connections/" in (await again.get("/ru")).text


# --- a removal that never came ---
# Bitrix24 does not send an event again (apidocs.bitrix24.ru/api-reference/events/index.html, "No retries").


class Away:
    """A database that is down: every use of the store fails."""

    def __getattr__(self, name: str) -> Any:
        raise OSError("the database is away")


async def limited(make: Callable[..., FastAPI], **limits: int) -> FastAPI:  # noqa: F811
    built: FastAPI = make(bitrix24_client_id=CLIENT_ID, bitrix24_client_secret=CLIENT_SECRET, **limits)
    await make.start(built)  # type: ignore[attr-defined]
    return built


@pytest.fixture
async def no_installs(engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM bitrix24_installs"))


@pytest.mark.usefixtures("no_installs")
async def test_a_removal_comes_through_whatever_else_the_cloud_sends(
    make: Callable[..., FastAPI],  # noqa: F811
    net: B24Net,
    engine: AsyncEngine,
) -> None:
    """The cloud sends the events of every portal from the same addresses, and an employee of any portal can
    make it send us theirs: neither the pages' limit nor those events may cost a removal."""
    app = await limited(make, rate_per_minute=5, rate_post_per_minute=2, rate_events_per_minute=6)
    for portal in (A, B):
        await install(app, net, portal)
        assert (await open_app(frame(app), net, portal)).status_code == 200
    junk = {"event": "ONCRMDEALADD", "auth[member_id]": MEMBER[B], "auth[application_token]": APP_TOKEN[B]}
    client = hook(app)
    for _ in range(40):
        assert (await client.post("/hooks/bitrix24/events", data=junk)).status_code == 200
    await removed(app, net)
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == [(MEMBER[B],)]
    await removed(app, net, B)
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


@pytest.mark.usefixtures("no_installs")
async def test_events_have_a_limit_of_their_own_and_junk_never_reaches_the_database(
    make: Callable[..., FastAPI],  # noqa: F811
    net: B24Net,
) -> None:
    app = await limited(make, rate_per_minute=5, rate_post_per_minute=2, rate_events_per_minute=3)
    client, url = hook(app), "/hooks/bitrix24/events"
    good = {
        "event": "ONAPPUNINSTALL",
        "ts": str(int(time.time())),
        "auth[member_id]": MEMBER[A],
        "auth[application_token]": "apptoken-guessed-000000",
    }
    store, app.state.store = app.state.store, Away()
    sent = len(net.requests)
    for junk in (
        {"event": "ONCRMDEALADD"},
        {"event": "ONAPPTEST"},
        {"event": "ONAPPUNINSTALL"},
        good | {"auth[member_id]": "' OR 1=1 --"},
        good | {"auth[member_id]": MEMBER[A] + "\x00"},
        good | {"auth[application_token]": "x" * 5000},
        good | {"event": "ONAPPINSTALL"},  # no refresh token
        good | {"event": "ONAPPUPDATE", "auth[refresh_token]": "a b\n"},
    ):
        assert (await client.post(url, data=junk)).status_code == 200
    assert (await client.post(url, content=b"x" * 70_000)).status_code == 413
    app.state.store = store
    assert len(net.requests) == sent
    assert [(await client.post(url, data=good)).status_code for _ in range(4)] == [200, 200, 200, 429]
    # a browser's installation step stays under the limit of the pages
    steps = [(await frame(app).post(f"{url}?DOMAIN={A}", data={})).status_code for _ in range(3)]
    assert steps == [403, 403, 429]


async def test_a_removal_that_came_while_the_database_was_down_is_found_by_the_sweep(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    now = int(time.time())
    await install(app, net, ts=now - 900)
    await open_app(frame(app), net)
    store, app.state.store = app.state.store, Away()
    with contextlib.suppress(OSError):
        await removed(app, net, ts=now)
    app.state.store = store
    assert len(await connections(engine)) == 1
    await sweep(store, app.state.connectors, app.state.connection_refs)
    assert await everything(engine) == (set(), ([], []), [], [])


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize(
    "answer", ["portal: not found", "the same with 403", "portal: not installed", "token server"]
)
async def test_the_sweep_erases_a_portal_whose_removal_never_came(
    app: FastAPI, net: B24Net, engine: AsyncEngine, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    now = int(time.time())
    await two_people(app, net, engine, now - 900)
    await install(app, net, B)
    await open_app(frame(app), net, B)
    await Browser(app).connect_bitrix24(f"https://{A}/rest/1/whsecrettoken123456/")
    net.remove(A)
    if answer == "the same with 403":
        net.portal_away = httpx.Response(403, json=NOT_FOUND)
    if answer == "portal: not installed":
        net.portal_away = httpx.Response(401, json=NOT_INSTALLED)
    if answer == "token server":
        net.portal_away = httpx.Response(401, json={"error": "expired_token"})
        net.server_away = httpx.Response(400, json={"error": "NOT_INSTALLED"})
    with caplog.at_level("INFO", logger="alnuzum_platform"):
        await sweep(app.state.store, app.state.connectors, app.state.connection_refs)
    left = await rows(engine, "SELECT account, status FROM crm_connections ORDER BY account")
    assert left == [(A, "active"), (MEMBER[B], "active")]  # the webhook of A and the application of B
    assert await kept_rows(engine) == ([], [])
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == [(MEMBER[B],)]
    assert "2 connection(s) erased" in caplog.text


@pytest.mark.usefixtures("no_rules")
@pytest.mark.parametrize(
    "case", ["dismissed employee", "keys of ours refused", "no access to the application", "all keys dead"]
)
async def test_dead_keys_alone_are_not_a_removal(
    app: FastAPI, net: B24Net, engine: AsyncEngine, case: str
) -> None:
    """A key dies with its employee too, and all of them would with a wrong secret of ours: the connection waits
    for a reconnect, the portal's data stays."""
    now = int(time.time())
    await two_people(app, net, engine, now - 900)
    kept, installs = (await everything(engine))[1:3]
    net.expired.update(net.access)
    if case == "dismissed employee":
        net.grants = {t: g for t, g in net.grants.items() if g[1] != "2"}
    elif case == "keys of ours refused":
        net.server_says = says(200, {"error": "wrong_client", "error_description": "Wrong client"})
    elif case == "no access to the application":
        net.portal_says = says(401, {"error": "user_access_error", "error_description": "no access"})
    else:
        net.grants = {}
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors, app.state.connection_refs)
    assert (await everything(engine))[1:3] == (kept, installs)
    states = sorted(s for (s,) in await rows(engine, "SELECT status FROM crm_connections"))
    assert states == (["active"] if case == "dismissed employee" else ["reauth_required"]) + [
        "reauth_required"
    ]


async def test_the_sweep_erases_a_connection_put_while_its_portal_was_removed(
    app: FastAPI, net: B24Net, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal lands between the check of an opening and its connection: that one has no installation."""
    from alnuzum_platform.store import ConnectionStore

    await install(app, net)
    real = ConnectionStore.put

    async def slow(self: ConnectionStore, *args: Any, **kw: Any) -> Any:
        await removed(app, net)
        return await real(self, *args, **kw)

    monkeypatch.setattr(ConnectionStore, "put", slow)
    await open_app(frame(app), net)
    assert len(await connections(engine)) == 1
    await sweep(app.state.store, app.state.connectors, app.state.connection_refs)
    assert await connections(engine) == set()


async def test_a_connection_erased_during_the_sweep_does_not_stop_the_round(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    await install(app, net, B)
    await open_app(frame(app), net, B)
    await install(app, net, A)
    await open_app(frame(app), net, A)
    store = app.state.store
    ids = {i.account: i.id for i in await store.list_active()}
    real = store.secrets

    async def secrets(conn: uuid.UUID) -> Any:
        if conn == ids[MEMBER[B]]:
            store.secrets = real  # once: the check of the removal opens this key too
            await removed(app, net, B)
        return await real(conn)

    store.secrets = secrets
    await sweep(store, app.state.connectors, app.state.connection_refs)
    assert await rows(engine, "SELECT account, checked_at IS NOT NULL FROM crm_connections") == [
        (MEMBER[A], True)
    ]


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
        await removed(built, net, A)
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


async def test_the_pages_promise_no_more_encryption_than_there_is(app: FastAPI, engine: AsyncEngine) -> None:
    """What is sealed is what the solutions declare; orders and voice notes are plain JSON, the nightly copy is a
    plain dump. The texts must not say otherwise."""
    sealed = {c.table for s in discover() for c in s.sealed}
    assert sealed == {"contract_runs", "contract_standards", "mail_runs", "winback_scans"}
    plain = await rows(
        engine,
        "SELECT table_name FROM information_schema.columns WHERE column_name = 'result' AND data_type = 'jsonb'",
    )
    assert {"orders_runs", "voice_runs"} <= {t for (t,) in plain}
    ru = (await hook(app).get("/ru/legal/privacy")).text
    en = (await hook(app).get("/en/legal/privacy")).text
    assert "тексты документов" not in ru and "texts of documents" not in en
    assert "разборы заявок и голосовых заметок" in ru and "without encryption of their own" in en
    for path in ("contracts", "mail"):
        for lang, wrong, right in (
            ("ru", "ашифрованная копия базы", "Ночная копия базы хранится до 14 дней"),
            ("en", "ncrypted copy of the database", "nightly copy of the database is kept for up to 14 days"),
        ):
            page = (await hook(app).get(f"/{lang}/{path}")).text
            assert wrong not in page and right in page, (lang, path)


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


async def test_the_portal_offers_only_the_solutions_that_work_with_a_crm(app: FastAPI, net: B24Net) -> None:
    """otp-guard writes into no CRM: the application page does not list it and its address leads nowhere, with a
    frame session and without; the home page of the platform keeps all."""
    solutions = {s.slug: s for s in discover()}
    assert [slug for slug, s in solutions.items() if not s.crm] == ["otp"]
    await install(app, net)
    client = frame(app)
    page = await open_app(client, net)
    offered = re.findall(r'href="/b24/go/ru/([a-z]+)"', page.text)
    assert offered == ["contracts", "mail", "orders", "voice", "winback"]
    for slug in offered:
        assert (await client.get(f"/b24/go/ru/{slug}")).headers["location"] == f"/ru/{slug}"
    for anybody in (client, frame(app), hook(app)):
        hidden = await anybody.get("/b24/go/ru/otp")
        assert hidden.status_code == 404 and "location" not in hidden.headers
    # the logo of every page in the frame leads home: there the list is the same, and otp does not open
    for lang in ("ru", "en"):
        home = await client.get(f"/{lang}")
        inside = re.findall(rf'<li><a href="/{lang}/([a-z]+)"', home.text)
        assert home.status_code == 200 and inside == offered
        for path in (f"/{lang}/otp", f"/{lang}/otp/challenge"):
            closed = await client.get(path)
            assert closed.status_code == 404, path
            assert f"frame-ancestors https://{A};" in closed.headers["content-security-policy"]
        for path in ("send", "verify"):
            assert (await client.post(f"/{lang}/otp/{path}", data={"csrf": "x"})).status_code == 404
        assert (await client.get(f"/{lang}/orders")).status_code == 200
    # outside a frame nothing changed
    home = await hook(app).get("/ru")
    assert all(f'href="/ru/{slug}"' in home.text for slug in solutions)
    assert (await hook(app).get("/ru/otp")).status_code == 200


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


@pytest.mark.parametrize("slug", ["orders", "voice", "contracts", "mail", "winback"])
async def test_a_target_the_person_picked_stays_after_an_error(
    app: FastAPI, net: B24Net, monkeypatch: pytest.MonkeyPatch, slug: str
) -> None:
    """In the portal a demo account must not turn into the portal itself, and outside it an own CRM into a
    demo: the second try would write elsewhere."""
    from alnuzum_crm.types import CrmKind
    from alnuzum_platform.store import ConnectionStore
    from alnuzum_winback.service import Winback, WinbackError

    async def unread(*args: Any, **kw: Any) -> None:
        raise WinbackError("e_crm")

    monkeypatch.setattr(Winback, "scan", unread)  # this form has no field to leave empty
    store: ConnectionStore = app.state.store
    demo = await store.put("demo", CrmKind.BITRIX24, WEBHOOK, {"webhook_url": WEBHOOK}, account="demo")
    app.state.orders_demo = {"amocrm": uuid.uuid4(), "bitrix24": demo.id}
    await install(app, net)
    inside, browser = frame(app), Browser(app)
    await open_app(inside, net)
    await browser.connect_bitrix24(WEBHOOK)
    page = (await browser.http.get(f"/ru/{slug}")).text
    (own,) = re.findall(r'value="(conn:[^"]+)"', page)
    for client, picked in ((inside, "demo:bitrix24"), (browser.http, own)):
        csrf = re.findall(r'name="csrf" value="([^"]+)"', (await client.get(f"/ru/{slug}")).text)[0]
        again = await client.post(
            f"/ru/{slug}", data={"csrf": csrf, "target": picked, "text": ""}, headers={"origin": ORIGIN}
        )
        assert again.status_code in (400, 422)
        assert chosen(again.text) == [picked]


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


# --- a request that names another portal than its token is of ---


async def of_portal(engine: AsyncEngine, member: str) -> tuple[Any, ...]:
    """Every row of a portal, and what the solutions keep."""
    return (
        await rows(engine, f"SELECT * FROM bitrix24_installs WHERE member_id = '{member}'"),  # noqa: S608
        await rows(engine, f"SELECT * FROM crm_connections WHERE account = '{member}' ORDER BY id"),  # noqa: S608
        await kept_rows(engine),
    )


async def event_naming(
    app: FastAPI, net: B24Net, named: str, event: str, token: str, portal: str = B, ts: int | None = None
) -> None:
    """An event of ``portal`` with its own keys and somebody else's ``member_id``."""
    form = {
        "event": event,
        "ts": str(ts or int(time.time())),
        "auth[member_id]": named,
        "auth[application_token]": token,
    }
    if event != "ONAPPUNINSTALL":
        form["auth[refresh_token]"] = net.issue(portal)
    assert (await hook(app).post("/hooks/bitrix24/events", data=form)).status_code == 200


@pytest.mark.usefixtures("no_rules")
async def test_a_portal_that_names_another_member_id_works_as_itself_and_touches_nothing_of_the_named(
    app: FastAPI, net: B24Net, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    """The owner of portal B writes the ``member_id`` of portal A into every request it can send: the
    installation, the step before it, an opening, an update and the removal."""
    caplog.set_level(logging.INFO, logger="alnuzum_platform.web.bitrix24")
    now = int(time.time())
    await two_people(app, net, engine, now - 3600)
    victim = await of_portal(engine, MEMBER[A])
    assert len(victim[1]) == 2
    asked = len(net.requests)
    ids = [str(row[0]) for row in victim[1]]

    step = await frame(app).post(
        f"/hooks/bitrix24/events?DOMAIN={B}", data={"REFRESH_ID": net.issue(B), "member_id": MEMBER[A]}
    )
    assert step.status_code == 200 and "b24-install.js" in step.text
    await event_naming(app, net, MEMBER[A], "ONAPPINSTALL", APP_TOKEN[B], ts=now)
    assert [r[0] for r in await rows(engine, "SELECT portal FROM bitrix24_installs ORDER BY portal")] == [
        A,
        B,
    ]
    assert await of_portal(engine, MEMBER[A]) == victim

    page = await open_app(frame(app), net, B, member=MEMBER[A])
    assert page.status_code == 200 and B in page.text and A not in page.text
    assert not any(i in page.text for i in ids)
    ((_, mine, _),) = [await of_portal(engine, MEMBER[B])]
    assert len(mine) == 1 and str(mine[0][0]) in page.text
    assert await of_portal(engine, MEMBER[A]) == victim

    await event_naming(app, net, MEMBER[A], "ONAPPUPDATE", NEW_TOKEN, ts=now + 1)
    assert await of_portal(engine, MEMBER[A]) == victim

    # the removal: B has the application still, then it has not
    await event_naming(app, net, MEMBER[A], "ONAPPUNINSTALL", NEW_TOKEN, ts=now + 2)
    assert len((await of_portal(engine, MEMBER[B]))[1]) == 1
    net.remove(B)
    await event_naming(app, net, MEMBER[A], "ONAPPUNINSTALL", NEW_TOKEN, ts=now + 3)
    assert (await of_portal(engine, MEMBER[B]))[:2] == ([], [])
    assert await of_portal(engine, MEMBER[A]) == victim
    assert not [r for r in net.requests[asked:] if r.url.host == A]  # nor was it asked anything
    said = [r.getMessage() for r in caplog.records if "names another portal" in r.getMessage()]
    assert len(said) == 6 and not any(MEMBER[A][:6] in x or MEMBER[B] in x for x in said)


@pytest.mark.usefixtures("no_rules")
async def test_a_removal_that_matches_two_installations_removes_neither(
    app: FastAPI, net: B24Net, engine: AsyncEngine
) -> None:
    """A self-hosted portal chooses its application token: the same one as another portal's proves nothing."""
    await install(app, net, A, token=NEW_TOKEN)
    await install(app, net, B, token=NEW_TOKEN)
    await open_app(frame(app), net, A)
    await open_app(frame(app), net, B)
    before = await everything(engine)
    net.remove(A)
    net.remove(B)
    await event_naming(app, net, "f" * 32, "ONAPPUNINSTALL", NEW_TOKEN, ts=int(time.time()) + 5)
    assert await everything(engine) == before
    await event_naming(
        app, net, "f" * 32, "ONAPPUNINSTALL", "apptoken-of-nobody-0123", ts=int(time.time()) + 5
    )
    assert await everything(engine) == before
    # named rightly, it is that one's
    await event_naming(app, net, MEMBER[A], "ONAPPUNINSTALL", NEW_TOKEN, ts=int(time.time()) + 5)
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(B,)]
