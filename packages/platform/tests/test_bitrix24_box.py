"""The application on a self-hosted Bitrix24. Its owner writes every answer of the portal, and anybody who reaches
it decides which address the token server names for it. So a key goes only to the address its own user opened the
application at, and what one address says decides about that address alone. It is off by default
(``bitrix24_app_self_hosted``); all but the first tests are with it on."""

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from alnuzum_crm import netguard
from alnuzum_crm.bitrix24 import is_cloud, portal_account
from alnuzum_crm.http import BAD_CERTIFICATE, RetryPolicy
from alnuzum_crm.testing import NO_METHOD
from alnuzum_crm.types import CrmKind
from alnuzum_platform import api
from alnuzum_platform import store as store_module
from alnuzum_platform.api import sweep
from alnuzum_platform.web import bitrix24_app
from alnuzum_platform.web.security import Sessions

from . import test_bitrix24_app as cloud
from .test_bitrix24_app import (  # noqa: F401  (fixtures)
    APP_TOKEN,
    CLIENT_ID,
    CLIENT_SECRET,
    MEMBER,
    A,
    B24Net,
    app,
    frame,
    hook,
    later,
    net,
    open_app,
    quick_portals,
    short_install_wait,
)
from .test_web import ORIGIN, SESSION_SECRET, Browser, make, rows  # noqa: F401  (fixture)

BOX, NEW, EVIL = "b24.example.com", "portal.example.com", "b24.evil.example.com"
KEY = "whsecrettoken123456"
EVENTS = "/hooks/bitrix24/events"
SIGNER = Sessions(SESSION_SECRET, secure=True)


@pytest.fixture(autouse=True)
def boxes(net: B24Net, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:  # noqa: F811
    """Three self-hosted portals and what their names resolve to."""
    monkeypatch.setenv("BITRIX24_APP_SELF_HOSTED", "true")
    for host, sign in ((BOX, "c"), (NEW, "c"), (EVIL, "e")):  # BOX moves to NEW: one portal
        monkeypatch.setitem(MEMBER, host, sign * 32)
        monkeypatch.setitem(APP_TOKEN, host, f"apptoken-{sign}-0123456789")
        net.portals.add(host)
    return {}


@pytest.fixture(autouse=True)
async def names(boxes: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    real = netguard.look_up

    async def fake(host: Any, port: Any, *a: Any, **kw: Any) -> list[Any]:
        if not str(host).endswith(".example.com"):
            return await real(host, port, *a, **kw)
        ip = boxes.get(str(host), "93.184.215.14")
        if not ip:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(netguard, "look_up", fake)
    return boxes


def sent_to(net: B24Net, host: str) -> list[httpx.Request]:  # noqa: F811
    return [r for r in net.requests if r.url.host == host]


async def connections(engine: AsyncEngine) -> list[tuple[Any, ...]]:
    return await rows(engine, "SELECT endpoint, account, status FROM crm_connections ORDER BY created_at")


async def installed(engine: AsyncEngine) -> list[str]:
    return [p for (p,) in await rows(engine, "SELECT portal FROM bitrix24_installs ORDER BY portal")]


def kept_as(portal: str) -> str:
    return portal_account(MEMBER[portal], portal)


# --- what a self-hosted portal does: it posts an event to every address of ours it was subscribed at ---


def subscribed(net: B24Net, portal: str, event: str) -> list[str]:  # noqa: F811
    return [handler for at, e, handler in sorted(net.handlers) if (at, e) == (portal, event)]


async def step(app: FastAPI, net: B24Net, portal: str, user: str = "1") -> httpx.Response:  # noqa: F811
    """The installation step in the portal's frame."""
    return await frame(app).post(
        f"{EVENTS}?DOMAIN={portal}&LANG=ru",
        data={"REFRESH_ID": net.issue(portal, user), "member_id": MEMBER[portal]},
        headers={"origin": f"https://{portal}"},
    )


async def post(app: FastAPI, address: str, form: dict[str, str]) -> None:  # noqa: F811
    assert address.startswith(f"{ORIGIN}{EVENTS}") and len(address) <= 255
    assert (await hook(app).post(address.removeprefix(ORIGIN), data=form)).status_code == 200


def event(name: str, portal: str, token: str | None = None, **auth: str) -> dict[str, str]:
    return {
        "event": name,
        "ts": str(int(time.time())),
        "auth[domain]": portal,
        "auth[member_id]": MEMBER[portal],
        "auth[application_token]": token or APP_TOKEN[portal],
    } | {f"auth[{k}]": v for k, v in auth.items()}


async def install(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    portal: str = A,
    *,
    token: str | None = None,
    user: str = "1",
) -> None:
    """From the Market; an update of the application is the same."""
    if is_cloud(portal):
        await cloud.install(app, net, portal, token=token, user=user)
        return
    net.away.discard(portal)
    await step(app, net, portal, user)
    for address in subscribed(net, portal, "ONAPPINSTALL"):
        form = event("ONAPPINSTALL", portal, token, refresh_token=net.issue(portal, user))
        await post(app, address, form)


async def uninstall(app: FastAPI, net: B24Net, portal: str, token: str | None = None) -> None:  # noqa: F811
    """The event alone, whatever the portal has."""
    for address in subscribed(net, portal, "ONAPPUNINSTALL"):
        await post(app, address, event("ONAPPUNINSTALL", portal, token))


async def removed(app: FastAPI, net: B24Net, portal: str, token: str | None = None) -> None:  # noqa: F811
    addresses = subscribed(net, portal, "ONAPPUNINSTALL")
    assert addresses
    net.remove(portal)
    for address in addresses:
        await post(app, address, event("ONAPPUNINSTALL", portal, token))


# --- off by default ---


@pytest.fixture
async def by_default(
    make: Any,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[FastAPI]:
    monkeypatch.delenv("BITRIX24_APP_SELF_HOSTED")
    built: FastAPI = make(bitrix24_client_id=CLIENT_ID, bitrix24_client_secret=CLIENT_SECRET)
    await make.start(built)
    yield built
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM bitrix24_installs"))


@pytest.mark.parametrize("named", [None, EVIL])
async def test_the_application_is_closed_to_a_self_hosted_portal_by_default(
    by_default: FastAPI,
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    named: str | None,
) -> None:
    """Whoever holds a token of the portal decides which address the token server names (seen live: it takes the
    ``Host`` of any request to the portal), so a key sent there may be sent to them."""
    if named:
        net.endpoint[BOX] = f"https://{named}/rest/"
    shown = await step(by_default, net, BOX)
    page = await open_app(frame(by_default), net, BOX)
    for answer in (shown, page):
        assert answer.status_code == 403 and "только в облачном" in answer.text and "вебхук" in answer.text
        assert f"frame-ancestors https://{BOX};" in answer.headers["content-security-policy"]
        assert "set-cookie" not in answer.headers
    signed = SIGNER.sign_at("b24-step", str(int(time.time())), "1", MEMBER[BOX], BOX)
    form = event("ONAPPINSTALL", BOX, refresh_token=net.issue(BOX))
    await post(by_default, f"{ORIGIN}{EVENTS}?at={signed}", form)
    assert net.requests == []  # not even an exchange of the token
    await post(by_default, f"{ORIGIN}{EVENTS}", form)
    assert not sent_to(net, BOX) and not sent_to(net, EVIL)
    assert await installed(engine) == [] and await connections(engine) == []


async def test_closed_to_self_hosted_portals_the_application_opens_in_the_cloud_and_the_webhook_works(
    by_default: FastAPI,
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(by_default, net, A)
    assert (await open_app(frame(by_default), net, A)).status_code == 200
    b = Browser(by_default)
    linked = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{BOX}/rest/1/{KEY}/"})
    assert linked.status_code == 303
    assert {(e, s) for e, _, s in await connections(engine)} == {(A, "active"), (BOX, "active")}


# --- the life of the application ---


def removal_address(portal: str) -> str:
    return f"{ORIGIN}{EVENTS}?at={SIGNER.sign_at('b24-removal', MEMBER[portal], portal)}"


async def test_installation_opening_update_and_removal_on_a_self_hosted_portal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    shown = await step(app, net, BOX)
    assert shown.status_code == 200 and "b24-install.js" in shown.text
    assert f"frame-ancestors https://{BOX};" in shown.headers["content-security-policy"]
    assert await installed(engine) == []  # the step alone keeps nothing
    await install(app, net, BOX)
    client = frame(app)
    page = await open_app(client, net, BOX)
    assert page.status_code == 200 and BOX in page.text
    assert f"frame-ancestors https://{BOX};" in page.headers["content-security-policy"]
    assert f"!{BOX}!" in page.headers["set-cookie"]
    # an update runs the step again, for whichever administrator makes it
    net.admins.add("7")
    await install(app, net, BOX, token="apptoken-updated-0123456789", user="7")
    assert await connections(engine) == [(BOX, kept_as(BOX), "active")]
    assert await sweep(app.state.store, app.state.connectors) == (1, 0)
    assert subscribed(net, BOX, "ONAPPUPDATE") == []
    assert len(subscribed(net, BOX, "ONAPPUNINSTALL")) == 1
    await removed(app, net, BOX)  # with the application token of before the update
    assert len(await connections(engine)) == 1
    net.handlers.add((BOX, "ONAPPUNINSTALL", removal_address(BOX)))
    await removed(app, net, BOX, token="apptoken-updated-0123456789")
    assert await connections(engine) == [] and await installed(engine) == []


async def test_a_removal_of_one_portal_leaves_the_webhook_and_the_neighbours(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    for portal in (A, BOX):
        await install(app, net, portal)
        await open_app(frame(app), net, portal)
    b = Browser(app)
    hook_of_box = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{BOX}/rest/1/{KEY}/"})
    assert hook_of_box.status_code == 303
    await removed(app, net, BOX)
    left = {(e, a) for e, a, _ in await connections(engine)}
    assert left == {(A, MEMBER[A]), (BOX, BOX)}
    assert await installed(engine) == [A]


class Unsure:
    """A portal that cannot reach the token server: ``times`` requests with a token it has not seen fail."""

    def __init__(self, net: B24Net, times: int) -> None:  # noqa: F811
        self.net, self.times, self.said = net, times, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.said < self.times:
            self.said += 1
            text = "Error connecting to authorization server"
            return httpx.Response(401, json={"error": "CONNECTION_ERROR", "error_description": text})
        self.net.portal_says = None
        try:
            return self.net.handler(request)
        finally:
            self.net.portal_says = self


@pytest.fixture
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RetryPolicy, "delay", lambda *_: 0.0)


@pytest.mark.usefixtures("no_pause")
async def test_an_installation_survives_a_portal_that_could_not_check_our_token_at_once(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """Its event comes once: seen live, both attempts to install failed so."""
    net.portal_says = Unsure(net, 2)
    await install(app, net, BOX)
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(BOX,)]


@pytest.mark.usefixtures("no_pause")
async def test_a_portal_that_cannot_check_our_token_keeps_its_connection(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    net.portal_says = Unsure(net, 10**6)
    await an_hour_later(app)
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors)
        assert await connections(engine) == [(BOX, kept_as(BOX), "active")]
    net.portal_says = None
    assert await sweep(app.state.store, app.state.connectors) == (1, 0)


# --- somebody else's address ---

#: what the token server names for the portal after a request with that ``Host``
NAMED = [
    f"https://{EVIL}/rest/",
    f"https://{NEW}/rest/",
    f"http://{BOX}/rest/",
    f"https://{BOX}:8443/rest/",
    "https://192.168.1.10/rest/",
    "http://crm.office.local/rest/",
    "",
]
GONE = {"error": "APPLICATION_NOT_FOUND", "error_description": "Application not found"}


def hosts(net: B24Net, since: int = 0) -> set[str]:  # noqa: F811
    return {r.url.host for r in net.requests[since:]} - {"oauth.bitrix24.tech"}


async def an_hour_later(app: FastAPI) -> None:  # noqa: F811
    """The access tokens of the connections are out of date: what a round usually finds."""
    store = app.state.store
    async with store._sessions.begin() as session:
        for (conn_id,) in (await session.execute(text("SELECT id FROM crm_connections"))).all():
            row = await store._row(session, conn_id, None, lock=True)
            past = {"expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
            store._seal(row, store._open(row, waiting=True) | past)


@pytest.mark.parametrize("named", [*NAMED, f"https://{A}/rest/"])
async def test_a_key_stays_at_the_address_its_owner_opened_whatever_the_token_server_names(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    named: str,
) -> None:
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    net.endpoint[BOX] = named
    for _ in range(3):
        await an_hour_later(app)  # each round begins with an exchange
        assert await sweep(app.state.store, app.state.connectors) == (1, 0)
        assert await connections(engine) == [(BOX, kept_as(BOX), "active")]
    assert await installed(engine) == [BOX]
    assert hosts(net) == {BOX}
    # nor does it when the connection is in doubt and the portal is asked about the application
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE crm_connections SET status = 'reauth_required'"))
    net.portal_says = lambda request: httpx.Response(401, json={"error": "expired_token"})
    await sweep(app.state.store, app.state.connectors)
    await uninstall(app, net, BOX)
    assert await installed(engine) == [BOX] and len(await connections(engine)) == 1
    assert hosts(net) == {BOX}


@pytest.mark.parametrize("named", NAMED)
async def test_an_installation_and_an_opening_do_not_look_at_the_address_the_token_server_names(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    named: str,
) -> None:
    """The administrator's key comes with an event, long after the step: it goes where the step was open."""
    net.endpoint[BOX] = named
    await install(app, net, BOX)
    assert await installed(engine) == [BOX]
    assert (await open_app(frame(app), net, BOX)).status_code == 200
    assert await connections(engine) == [(BOX, kept_as(BOX), "active")]
    assert hosts(net) == {BOX}


async def test_a_self_hosted_portal_called_a_cloud_one_opens_nothing_and_is_not_sent_there(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """In the cloud the vendor names the address, so a name of the cloud binds; whoever sent it to a self-hosted
    portal must not choose where its people are told to go."""
    await install(app, net, BOX)
    sent = len(net.requests)
    net.endpoint[BOX] = f"https://{A}/rest/"
    for shown in (await step(app, net, BOX), await open_app(frame(app), net, BOX)):
        assert shown.status_code == 403 and "не подтвердил" in shown.text and A not in shown.text
    # the same frame at the cloud portal's address: a portal nobody has installed
    page = await open_app(frame(app), net, BOX, domain=A, headers={"origin": f"https://{A}"})
    assert page.status_code == 409
    assert hosts(net, sent) == set() and await connections(engine) == []


async def test_a_token_of_a_cloud_portal_opens_nothing_at_an_address_of_ones_own(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(app, net, A)
    await install(app, net, EVIL)
    sent = len(net.requests)
    for path in ("/b24/app", EVENTS):
        page = await frame(app).post(
            f"{path}?DOMAIN={EVIL}", data={"REFRESH_ID": net.issue(A)}, headers={"origin": f"https://{EVIL}"}
        )
        assert page.status_code == 403
    page = await open_app(frame(app), net, EVIL, domain=A, headers={"origin": f"https://{A}"})
    assert page.status_code == 403 and EVIL not in page.text
    assert hosts(net, sent) == set() and await connections(engine) == []


# --- the installation event: whose key it brings and where that key may go ---


def signed(portal: str, user: str = "1", *, ago: int = 0, by: Sessions = SIGNER) -> str:
    return by.sign_at("b24-step", str(int(time.time()) - ago), user, MEMBER[portal], portal)


@pytest.mark.parametrize(
    "case",
    [
        "no signature",
        "signature of nobody",
        "signature of another secret",
        "address changed",
        "signed for the removal",
        "signed for another user",
        "signed for another portal",
        "a step of two days ago",
        "an update",
        "not letters",
    ],
)
async def test_an_administrators_key_goes_nowhere_without_the_step_of_that_administrator(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    net.endpoint[BOX] = f"https://{EVIL}/rest/"
    name, at = "ONAPPINSTALL", signed(BOX)
    if case == "no signature":
        at = ""
    elif case == "signature of nobody":
        at = "x" * 43 + at[43:]
    elif case == "signature of another secret":
        at = signed(BOX, by=Sessions("another-secret-of-somebody-else-0123456789", secure=True))
    elif case == "address changed":
        at = at.removesuffix(BOX) + EVIL
    elif case == "signed for the removal":
        at = SIGNER.sign_at("b24-removal", MEMBER[BOX], BOX)
    elif case == "signed for another user":  # an employee passed the step at an address of their own
        monkeypatch.setitem(MEMBER, EVIL, MEMBER[BOX])
        at = signed(EVIL, "2")
    elif case == "signed for another portal":
        at = signed(EVIL)
    elif case == "a step of two days ago":  # the name may have another owner by now
        at = signed(BOX, ago=2 * 86400)
    elif case == "an update":
        name = "ONAPPUPDATE"
    else:
        at = "подпись.1.1.x"
    query = f"?at={at}" if at else ""
    form = event(name, BOX, refresh_token=net.issue(BOX))
    assert (await hook(app).post(f"{EVENTS}{query}", data=form)).status_code == 200
    assert hosts(net) == set()
    assert await installed(engine) == []


async def test_an_employee_installs_nothing_at_the_portal_and_only_their_own_at_another_address(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User 2 is no administrator and runs a server at EVIL that says otherwise."""
    monkeypatch.setitem(MEMBER, EVIL, MEMBER[BOX])
    await install(app, net, BOX)
    await install(app, net, BOX, user="2", token="apptoken-of-an-employee-01")
    assert await rows(engine, "SELECT app_token_hash FROM bitrix24_installs") == [
        (store_module._token_hash(APP_TOKEN[BOX]),)
    ]
    net.admins = {"1", "2"}
    sent = len(net.requests)
    await install(app, net, EVIL, user="2")
    assert await installed(engine) == [EVIL, BOX]
    assert hosts(net, sent) == {EVIL}
    at_evil = [json.loads(r.content)["auth"] for r in sent_to(net, EVIL)]
    assert at_evil and all(net.user_of[key] == "2" for key in at_evil)  # nobody else's


async def test_a_step_at_a_name_too_long_for_the_portals_table_says_so(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The portal keeps 255 characters of a handler: a signature cut short would lose the installation."""
    long = ".".join(["a" * 50] * 3) + ".example.com"
    monkeypatch.setitem(MEMBER, long, "9" * 32)
    net.portals.add(long)
    shown = await step(app, net, long)
    assert shown.status_code == 403 and "не может работать с порталом" in shown.text
    assert hosts(net) == set()


# --- one member_id at two addresses: two portals ---


async def kept_for(engine: AsyncEngine, portal: str) -> list[Any]:
    """Every row of a portal, but for when it was last looked at."""
    key = kept_as(portal)
    return [
        await rows(engine, f"SELECT * FROM bitrix24_installs WHERE member_id = '{key}'"),  # noqa: S608
        await rows(
            engine,
            "SELECT id, owner, endpoint, status, last_error, meta, secret FROM crm_connections"  # noqa: S608
            f" WHERE account = '{key}' ORDER BY id",
        ),
        await rows(
            engine,
            "SELECT w.* FROM crm_writes w JOIN crm_connections c ON c.id = w.connection_id"  # noqa: S608
            f" WHERE c.account = '{key}' ORDER BY w.id",
        ),
    ]


async def in_use(app: FastAPI, net: B24Net, engine: AsyncEngine, portal: str) -> list[Any]:  # noqa: F811
    """Two employees, each with a write in the journal."""
    await install(app, net, portal)
    for user in ("1", "2"):
        await open_app(frame(app), net, portal, user=user)
    store = app.state.store
    found = await rows(engine, f"SELECT id, owner FROM crm_connections WHERE account = '{kept_as(portal)}'")  # noqa: S608
    for conn_id, owner in found:
        await store.start_write(conn_id, owner, "deal", 100)
    kept = await kept_for(engine, portal)
    assert [len(x) for x in kept] == [1, 2, 2]
    return kept


@pytest.fixture
def same_portal(monkeypatch: pytest.MonkeyPatch) -> None:
    """EVIL calls itself the portal at BOX: its people hold tokens of the same ``member_id``, and its
    application token is the same one."""
    monkeypatch.setitem(MEMBER, EVIL, MEMBER[BOX])
    monkeypatch.setitem(APP_TOKEN, EVIL, APP_TOKEN[BOX])


@pytest.mark.usefixtures("same_portal")
async def test_whoever_calls_themselves_the_portal_sees_changes_and_erases_nothing_of_it(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    victim = await in_use(app, net, engine, BOX)
    ids = [str(row[0]) for row in victim[1]]
    sent = len(net.requests)
    page = await open_app(frame(app), net, EVIL)  # before an installation of its own
    assert page.status_code == 409 and BOX not in page.text
    await install(app, net, EVIL)
    client = frame(app)
    page = await open_app(client, net, EVIL)
    home = await client.get("/ru")
    assert page.status_code == 200 and not any(i in page.text + home.text for i in ids)
    for conn_id in ids:
        assert (await client.get(f"/ru/connections/{conn_id}")).status_code == 404
    assert await kept_for(engine, BOX) == victim
    # a new application token, the removal, another installation from scratch, and the same with the plain event
    await install(app, net, EVIL, token="apptoken-of-the-other-one-1")
    net.handlers = {h for h in net.handlers if h[0] != EVIL or h[1] == "ONAPPINSTALL"}
    await install(app, net, EVIL)
    assert await kept_for(engine, BOX) == victim
    await open_app(client, net, EVIL)  # the one from scratch may have taken the connection away
    await removed(app, net, EVIL)
    assert await kept_for(engine, EVIL) == [[], [], []]
    await post(app, f"{ORIGIN}{EVENTS}", event("ONAPPUNINSTALL", BOX))
    assert await kept_for(engine, BOX) == victim
    assert BOX not in hosts(net, sent)  # it was asked nothing and shown no key
    assert (await open_app(frame(app), net, BOX, user="2")).status_code == 200


@pytest.mark.usefixtures("same_portal")
@pytest.mark.parametrize("how", ["event", "round"])
@pytest.mark.parametrize(("gone", "stays"), [(BOX, EVIL), (EVIL, BOX)])
async def test_a_removal_at_one_address_erases_that_address_alone(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    how: str,
    gone: str,
    stays: str,
) -> None:
    await in_use(app, net, engine, gone)
    await in_use(app, net, engine, stays)
    if how == "event":
        await removed(app, net, gone)
    else:
        net.remove(gone)
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors)
    assert await kept_for(engine, gone) == [[], [], []]
    assert [len(x) for x in await kept_for(engine, stays)] == [1, 2, 2]
    assert {(e, s) for e, _, s in await connections(engine)} == {(stays, "active")}


@pytest.mark.usefixtures("same_portal")
@pytest.mark.parametrize(
    "case", ["no signature", "of another address", "of the step", "of another token", "of nobody"]
)
async def test_a_removal_event_counts_only_at_the_address_signed_for_that_portal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    case: str,
) -> None:
    """The portal has removed the application, so an event taken for its own would erase it."""
    victim = await in_use(app, net, engine, BOX)
    net.remove(BOX)
    sent = len(net.requests)
    at = {
        "no signature": "",
        "of another address": SIGNER.sign_at("b24-removal", MEMBER[EVIL], EVIL),
        "of the step": signed(BOX),
        "of another token": SIGNER.sign_at("b24-removal", MEMBER[BOX], BOX),
        "of nobody": "x" * 43 + f".{MEMBER[BOX]}.{BOX}",
    }[case]
    token = "apptoken-guessed-000000" if case == "of another token" else None
    await post(app, f"{ORIGIN}{EVENTS}" + (f"?at={at}" if at else ""), event("ONAPPUNINSTALL", BOX, token))
    assert await kept_for(engine, BOX) == victim
    assert len(net.requests) == sent


# --- the token server's word is about the member_id, not about an address ---


async def marked(engine: AsyncEngine) -> list[bool]:
    return [m for (m,) in await rows(engine, "SELECT removed_at IS NOT NULL FROM bitrix24_installs")]


def server_forgets(net: B24Net) -> None:  # noqa: F811
    """A copy of the portal has removed the application: to the token server it is gone from them all."""
    net.server_says = lambda request: httpx.Response(401, json={"error": "NOT_INSTALLED"})


@pytest.mark.parametrize("how", ["event", "round"])
@pytest.mark.parametrize("status", ["active", "reauth_required"])
async def test_a_portal_that_has_the_application_outweighs_the_token_server(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    how: str,
    status: str,
) -> None:
    await in_use(app, net, engine, BOX)
    server_forgets(net)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE crm_connections SET status = :s"), {"s": status})
    if how == "event":
        await uninstall(app, net, BOX)
    await sweep(app.state.store, app.state.connectors)
    assert [len(x) for x in await kept_for(engine, BOX)] == [1, 2, 2]
    assert await marked(engine) == [False]


@pytest.mark.parametrize("how", ["event", "round"])
@pytest.mark.parametrize("portal", ["refuses the old key", "does not answer", "asked the token server"])
@pytest.mark.parametrize("then", ["nothing", "installed again", "answers", "says no"])
async def test_the_token_servers_word_alone_waits_a_week(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    how: str,
    portal: str,
    then: str,
) -> None:
    await in_use(app, net, engine, BOX)
    server_forgets(net)
    await an_hour_later(app)

    def says(request: httpx.Request) -> httpx.Response:
        if portal == "does not answer":
            raise httpx.ConnectError("down")
        # a portal that does not know a token passes on what the token server says of it
        asked = portal == "asked the token server"
        return httpx.Response(401, json=cloud.NOT_INSTALLED if asked else {"error": "expired_token"})

    net.portal_says = says
    if how == "event":
        await uninstall(app, net, BOX)
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors)
    assert [len(x) for x in await kept_for(engine, BOX)] == [1, 2, 2]
    assert await marked(engine) == [True]
    await later(engine, 6)
    await sweep(app.state.store, app.state.connectors)
    assert [len(x) for x in await kept_for(engine, BOX)] == [1, 2, 2]
    if then == "installed again":
        net.portal_says = net.server_says = None
        await install(app, net, BOX)
        assert await marked(engine) == [False]
    elif then == "answers":
        net.portal_says = None
    elif then == "says no":
        net.portal_says = lambda request: httpx.Response(401, json=GONE)
        await sweep(app.state.store, app.state.connectors)
        assert await kept_for(engine, BOX) == [[], [], []]
        return
    await later(engine, 2)
    await sweep(app.state.store, app.state.connectors)
    assert [len(x) for x in await kept_for(engine, BOX)] == ([0, 0, 0] if then == "nothing" else [1, 2, 2])


@pytest.mark.parametrize(
    "server_says",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(
            401, json={"error": "NOT_INSTALLED", "error_description": "Application not installed"}
        ),
    ],
    ids=["dead keys", "not installed"],
)
async def test_a_removal_is_found_when_no_key_of_a_self_hosted_portal_works(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    server_says: httpx.Response,
) -> None:
    """The portal itself tells the old key of a removed application."""
    net.server_away = server_says
    await install(app, net, BOX)
    for user in range(1, 9):
        await open_app(frame(app), net, BOX, user=str(user))
    await an_hour_later(app)
    net.remove(BOX)
    await sweep(app.state.store, app.state.connectors)
    assert await connections(engine) == [] and await installed(engine) == []


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(429, json={"error": "QUERY_LIMIT_EXCEEDED"}),
        httpx.Response(403, text="<html>Forbidden</html>"),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(400, json={"error": "wrong_client"}),
        httpx.Response(400, json={"error": "invalid_client"}),
        httpx.Response(503),
    ],
    ids=["dead key", "too many requests", "forbidden", "maintenance", "our id refused", "our secret", "down"],
)
async def test_a_refusal_of_the_token_server_is_not_a_removal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    answer: httpx.Response,
) -> None:
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    await an_hour_later(app)
    net.server_says = lambda request: answer
    net.portal_says = lambda request: httpx.Response(401, json={"error": "expired_token"})
    await uninstall(app, net, BOX)
    await later(engine, 30)
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors)
    assert len(await connections(engine)) == 1 and await installed(engine) == [BOX]


# --- a portal at a new address ---


async def test_a_portal_that_moved_is_told_to_install_again_and_its_old_data_goes_with_the_last_key(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """BOX and NEW have one ``member_id``: the administrator has changed the address of the portal."""
    old = await in_use(app, net, engine, BOX)
    sent = len(net.requests)
    page = await open_app(frame(app), net, NEW)
    assert page.status_code == 409 and BOX not in page.text
    for words in (
        "По этому адресу портала приложение не установлено",
        "удалите приложение и",
        "новая установка",
    ):
        assert words in page.text
    assert await kept_for(engine, BOX) == old and hosts(net, sent) == set()

    # removed and installed again: the old address answers no more, its connections have nothing to say
    def moved(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no such server")

    addresses = subscribed(net, BOX, "ONAPPUNINSTALL")
    net.portal_says = moved
    for address in addresses:
        await post(app, address, event("ONAPPUNINSTALL", BOX))
    net.portal_says = None
    await install(app, net, NEW)
    client = frame(app)
    assert (await open_app(client, net, NEW)).status_code == 200
    assert await installed(engine) == [BOX, NEW]
    assert [len(x) for x in await kept_for(engine, BOX)] == [1, 2, 2]
    async with engine.begin() as conn:  # nobody can open the old ones: their keys are erased after 30 days
        await conn.execute(
            text("UPDATE crm_connections SET seen_at = now() - interval '31 days' WHERE endpoint = :at"),
            {"at": BOX},
        )
    await app.state.store.expire_unseen(30)
    await later(engine, 8)
    await sweep(app.state.store, app.state.connectors)
    assert await kept_for(engine, BOX) == [[], [], []]
    assert await installed(engine) == [NEW]
    assert [(e, s) for e, _, s in await connections(engine)] == [(NEW, "active")]


async def test_a_mark_of_a_removal_nobody_confirmed_goes_when_the_portal_answers(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """An employee knows the application token and the address of the event: a portal down for a moment loses
    nothing by it."""
    await in_use(app, net, engine, BOX)
    net.portal_says = lambda request: httpx.Response(502, text="<html>bad gateway</html>")
    await uninstall(app, net, BOX)
    assert await marked(engine) == [True]
    await later(engine, 8)
    await sweep(app.state.store, app.state.connectors)
    assert [len(x) for x in await kept_for(engine, BOX)] == [1, 2, 2]
    net.portal_says = None
    await sweep(app.state.store, app.state.connectors)
    assert await marked(engine) == [False]
    assert [len(x) for x in await kept_for(engine, BOX)] == [1, 2, 2]


async def test_a_key_of_a_portal_registered_anew_is_kept_and_goes_to_no_other_address(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """The token server names another ``member_id`` for it."""
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    net.grants = {t: (EVIL, user) for t, (_, user) in net.grants.items()}
    await an_hour_later(app)
    for _ in range(3):
        await sweep(app.state.store, app.state.connectors)
        assert await connections(engine) == [(BOX, kept_as(BOX), "reauth_required")]
    assert hosts(net) == {BOX}
    ((_, secrets),) = await app.state.store.portal_keys(kept_as(BOX), 5)
    assert secrets["refresh_token"] in net.grants  # the last one handed out


@pytest.mark.parametrize("known", [False, True], ids=["old keys refused", "old keys name the new portal"])
async def test_a_portal_registered_anew_at_the_same_address_is_another_portal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
) -> None:
    """A self-hosted portal with another licence key gets another ``member_id`` and keeps its address (seen
    live). The new portal sees nothing of the old one, and the old one's connection does not stay active."""
    browser = frame(app)
    await install(app, net, BOX)
    old_page = await open_app(browser, net, BOX)
    first = kept_as(BOX)
    ((old_id,),) = await rows(engine, "SELECT id FROM crm_connections")
    assert str(old_id) in old_page.text
    monkeypatch.setitem(MEMBER, BOX, "f" * 32)
    second = kept_as(BOX)
    if not known:
        net.grants.clear()
    net.handlers.clear()
    await install(app, net, BOX, token="apptoken-second-0123456789")
    assert await connections(engine) == [(BOX, first, "active")]  # nothing of the old one is touched
    page = await open_app(browser, net, BOX)  # the same person in the same browser
    assert page.status_code == 200 and str(old_id) not in page.text
    assert await connections(engine) == [(BOX, first, "active"), (BOX, second, "active")]
    assert (await browser.get(f"/ru/connections/{old_id}")).status_code == 404
    await an_hour_later(app)
    await sweep(app.state.store, app.state.connectors)
    left = {account: status for _, account, status in await connections(engine)}
    assert left.get(first) != "active" and left[second] == "active"


# --- what the frame says about an address ---


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.7", "169.254.169.254", "::1", "::ffff:10.0.0.7", ""])
async def test_a_portal_whose_name_leads_inside_gets_no_connection(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    names: dict[str, str],
    ip: str,
) -> None:
    """No such name and a name of an internal address read the same."""
    await install(app, net, BOX)
    names[BOX] = ip
    page = await open_app(frame(app), net, BOX)
    assert page.status_code == 403 and "не отвечает из интернета" in page.text
    assert (ip or "example") not in page.text.replace(BOX, "") and "resolve" not in page.text
    b = Browser(app)
    form = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{BOX}/rest/1/{KEY}/"})
    assert form.status_code == 400 and "не отвечает из интернета" in form.text and KEY not in form.text
    assert await connections(engine) == []


@pytest.mark.parametrize(
    "origin", [f"http://{BOX}", f"https://{BOX}:8443", "http://10.0.0.7", "https://b24.local"]
)
async def test_a_portal_open_over_http_or_on_a_port_reads_why(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    origin: str,
) -> None:
    for path in ("/b24/app", EVENTS):
        page = await frame(app).post(
            f"{path}?DOMAIN={origin.split('//')[1]}&LANG=en",
            data={"REFRESH_ID": net.issue(BOX)},
            headers={"origin": origin},
        )
        assert page.status_code == 403 and "public name" in page.text
        assert f"frame-ancestors {origin};" in page.headers["content-security-policy"]
        assert "x-frame-options" not in page.headers and "set-cookie" not in page.headers
    assert net.requests == []


async def test_an_origin_that_is_no_address_never_reaches_a_header(app: FastAPI) -> None:  # noqa: F811
    for origin in ("https://x; script-src *", "https://a.example.com 'self'", "null", "*"):
        page = await frame(app).post(
            "/b24/app", params={"DOMAIN": origin.removeprefix("https://")}, headers={"origin": origin}
        )
        assert page.status_code == 403
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


# --- what a portal may say and how long ---


async def test_a_key_the_portal_quotes_stays_out_of_logs_errors_and_the_journal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    b = Browser(app)
    made = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{BOX}/rest/1/{KEY}/"})
    page = made.headers["location"]
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    said: list[str] = []

    def quoting(request: httpx.Request) -> httpx.Response:
        auth = json.loads(request.content).get("auth") or KEY
        said.append(auth)
        return httpx.Response(400, json={"error": auth, "error_description": f"no {auth}"})

    net.portal_says = quoting
    refused = await b.post(f"{page}/check", {})
    await sweep(app.state.store, app.state.connectors)
    await app.state.rest_journal.flush()
    kept = await rows(engine, "SELECT error FROM crm_writes UNION ALL SELECT last_error FROM crm_connections")
    kept += await rows(engine, "SELECT error FROM bitrix24_requests")
    everything = caplog.text + str(kept) + refused.headers["location"] + (await b.http.get(page)).text
    assert KEY in said and any(s.startswith("AT-") for s in said)
    assert not [s for s in set(said) if s in everything]
    assert ("other",) in kept


async def test_a_slow_portal_does_not_hold_the_round_of_the_others(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "CHECK_TIME", 0.4)
    monkeypatch.setattr(bitrix24_app, "ASK_TIME", 0.4)
    store = app.state.store
    for i in range(6):
        await store.create(
            f"s{i}",
            CrmKind.BITRIX24,
            "",
            {"webhook_url": f"https://{BOX}/rest/{i + 1}/{KEY}/"},
            account=f"x{i}",
        )

    async def never(*a: Any, **kw: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr("alnuzum_crm.bitrix24.Bitrix24.account", never)
    started = asyncio.get_running_loop().time()
    assert await sweep(store, app.state.connectors) == (6, 0)
    assert asyncio.get_running_loop().time() - started < 2
    assert set(await rows(engine, "SELECT status, last_error FROM crm_connections")) == {
        ("active", "unavailable")
    }


@pytest.mark.parametrize(
    ("raised", "words"),
    [
        (httpx.ConnectError("refused"), "не отвечает из интернета"),
        (httpx.ReadTimeout("slow"), "не отвечает из интернета"),
        (BAD_CERTIFICATE, "Сертификат портала"),
    ],
)
async def test_the_webhook_form_says_what_the_owner_can_fix(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    raised: Any,
    words: str,
) -> None:
    import ssl

    def broken(request: httpx.Request) -> httpx.Response:
        if raised == BAD_CERTIFICATE:
            raise httpx.ConnectError("tls") from ssl.SSLCertVerificationError(1, "self-signed certificate")
        raise raised

    net.portal_says = broken
    b = Browser(app)
    form = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{BOX}/rest/1/{KEY}/"})
    assert form.status_code == 400 and words in form.text and KEY not in form.text
    cloud = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{A}/rest/1/{KEY}/"})
    assert "Не удалось связаться с CRM" in cloud.text


@pytest.mark.parametrize(
    ("path", "words"),
    [
        ("/ru/support", "Коробочный подключается вебхуком, если он доступен из интернета"),
        ("/en/support", "A self-hosted one connects by a webhook if it is reachable"),
        ("/ru/connect/bitrix24", "Коробочный подойдёт, если он доступен из интернета"),
        ("/en/connect/bitrix24", "A self-hosted one will do if it is reachable"),
    ],
)
async def test_the_pages_say_which_portals_work(app: FastAPI, path: str, words: str) -> None:  # noqa: F811
    assert words in (await hook(app).get(path)).text


async def test_a_check_that_meets_a_missing_method_says_what_to_update(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
) -> None:
    b = Browser(app)
    page = f"/ru/connections/{await b.connect_bitrix24(f'https://{BOX}/rest/1/{KEY}/')}"

    def old(request: httpx.Request) -> httpx.Response:
        if "crm.currency" in request.url.path:
            return httpx.Response(200, json={"result": "RUB"})
        return httpx.Response(404, json=NO_METHOD)

    net.portal_says = old
    done = await b.post(f"{page}/check")
    said = (await b.http.get(done.headers["location"])).text
    assert 'data-lacks="crm.deal.add"' in said and "Обновите на портале платформу и модуль CRM" in said
    assert "не записано: на портале нет метода crm.deal.add" in said and "lacks:" not in said
    # the code comes in the address: another one shows as before, and nothing but a method passes for one
    other = (await b.http.get(f"{page}?n=rejected&code=ERROR_CORE")).text
    assert "CRM отказала в записи (ERROR_CORE)" in other and "data-lacks" not in other
    odd = (await b.http.get(f"{page}?n=rejected&code=lacks:<b>x")).text
    assert "data-lacks" not in odd and "lacks:&lt;b&gt;x" in odd


async def test_a_portal_without_its_crm_module_is_not_called_unreachable(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
) -> None:
    net.portal_says = lambda request: httpx.Response(404, json=NO_METHOD)
    b = Browser(app)
    form = await b.post("/ru/connect/bitrix24", {"webhook_url": f"https://{BOX}/rest/1/{KEY}/"})
    assert form.status_code == 400 and "нет нужной функции модуля CRM" in form.text
    assert "не отвечает из интернета" not in form.text


async def test_a_name_that_fails_between_the_check_and_the_write_is_said_on_the_page(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await install(app, net, BOX)

    async def fails(host: str) -> None:
        raise netguard.Unresolved(host)

    monkeypatch.setattr(store_module, "check_portal", fails)  # the page has looked at the name already
    page = await open_app(frame(app), net, BOX)
    assert page.status_code == 403 and "не отвечает из интернета" in page.text


@pytest.mark.parametrize(
    ("lang", "words"), [("ru", "действующая подписка «Маркетплейс»"), ("en", "an active Market subscription")]
)
async def test_an_opening_without_an_installation_names_the_subscription_to_a_self_hosted_portal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    lang: str,
    words: str,
) -> None:
    """Without it the portal passes the installation step and never sends ``ONAPPINSTALL`` (seen live)."""
    for portal, said in ((BOX, True), (A, False)):
        page = await frame(app).post(
            f"/b24/app?DOMAIN={portal}&LANG={lang}",
            data={"REFRESH_ID": net.issue(portal)},
            headers={"origin": f"https://{portal}"},
        )
        assert page.status_code == 409 and (words in page.text) is said
