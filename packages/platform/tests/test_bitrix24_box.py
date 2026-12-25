"""The application on a self-hosted Bitrix24. Its owner writes every answer of the portal, and anybody with a token
of it decides which address the token server names for it, so nothing here may depend on either beyond the portal's
own data. It is off by default (``bitrix24_app_self_hosted``); all but the first tests are with it on."""

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from alnuzum_crm import netguard
from alnuzum_crm.http import BAD_CERTIFICATE, RetryPolicy
from alnuzum_crm.testing import NO_METHOD
from alnuzum_crm.types import CrmKind
from alnuzum_platform import api
from alnuzum_platform import store as store_module
from alnuzum_platform.api import sweep
from alnuzum_platform.web import bitrix24_app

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
    install,
    net,
    open_app,
    quick_portals,
    removed,
    short_install_wait,
    uninstall,
)
from .test_web import Browser, make, rows  # noqa: F401  (fixture)

BOX, NEW, EVIL = "b24.example.com", "portal.example.com", "b24.evil.example.com"
KEY = "whsecrettoken123456"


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
    step = await frame(by_default).post(
        f"/hooks/bitrix24/events?DOMAIN={BOX}&LANG=ru",
        data={"REFRESH_ID": net.issue(BOX), "member_id": MEMBER[BOX]},
        headers={"origin": f"https://{BOX}"},
    )
    page = await open_app(frame(by_default), net, BOX)
    for answer in (step, page):
        assert answer.status_code == 403 and "только в облачном" in answer.text and "вебхук" in answer.text
        assert f"frame-ancestors https://{BOX};" in answer.headers["content-security-policy"]
        assert "set-cookie" not in answer.headers
    assert net.requests == []  # not even an exchange of the token
    assert (await install(by_default, net, BOX)).status_code == 200
    assert not sent_to(net, BOX) and not sent_to(net, EVIL)
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    assert await connections(engine) == []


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


async def test_installation_opening_update_and_removal_on_a_self_hosted_portal(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    step = await frame(app).post(
        f"/hooks/bitrix24/events?DOMAIN={BOX}&LANG=ru",
        data={"REFRESH_ID": net.issue(BOX), "member_id": MEMBER[BOX]},
        headers={"origin": f"https://{BOX}"},
    )
    assert "b24_install" in step.text or "installFinish" in step.text or step.status_code == 200
    assert f"frame-ancestors https://{BOX};" in step.headers["content-security-policy"]
    await install(app, net, BOX)
    client = frame(app)
    page = await open_app(client, net, BOX)
    assert page.status_code == 200 and BOX in page.text
    assert f"frame-ancestors https://{BOX};" in page.headers["content-security-policy"]
    assert f"!{BOX}!" in page.headers["set-cookie"]
    await install(app, net, BOX, token="apptoken-updated-0123456789", event="ONAPPUPDATE")
    assert await connections(engine) == [(BOX, MEMBER[BOX], "active")]
    assert await sweep(app.state.store, app.state.connectors) == (1, 0)
    await removed(app, net, BOX, token="apptoken-updated-0123456789")
    assert await connections(engine) == []
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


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
        assert await connections(engine) == [(BOX, MEMBER[BOX], "active")]
    net.portal_says = None
    assert await sweep(app.state.store, app.state.connectors) == (1, 0)


# --- somebody else's address ---


async def test_a_portal_that_names_anothers_address_sees_and_erases_nothing_of_it(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """Installed at its own address, then the token server is told A's."""
    await install(app, net, A)
    theirs = frame(app)
    await open_app(theirs, net, A)
    await install(app, net, EVIL)
    net.endpoint[EVIL] = f"https://{A}/rest/"
    client = frame(app)
    page = await open_app(client, net, EVIL, domain=A, headers={"origin": f"https://{A}"})
    assert page.status_code == 200  # its own connection, with a token A does not take
    found = await rows(engine, "SELECT owner, account FROM crm_connections ORDER BY created_at")
    assert [a for _, a in found] == [MEMBER[A], MEMBER[EVIL]] and found[0][0] != found[1][0]
    # its application token cannot remove A's installation, and its own removal takes only its own
    await uninstall(app, A, token=APP_TOKEN[EVIL])
    net.portal_says = lambda r: httpx.Response(401, json={"error": "APPLICATION_NOT_FOUND"})
    await uninstall(app, EVIL)
    net.portal_says = None
    assert [a for _, a, _ in await connections(engine)] == [MEMBER[A]]
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == [(MEMBER[A],)]


async def test_a_token_shown_under_anothers_address_opens_nothing(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(app, net, A)
    await install(app, net, EVIL)
    before = len(net.requests)
    page = await open_app(frame(app), net, EVIL, domain=A, headers={"origin": f"https://{A}"})
    assert page.status_code == 403 and EVIL in page.text  # where its own portal is
    assert {r.url.host for r in net.requests[before:]} == {"oauth.bitrix24.tech"}
    assert await connections(engine) == []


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
    "endpoint", [f"http://{BOX}/rest/", f"https://{BOX}:8443/rest/", "https://10.0.0.7/rest/"]
)
async def test_an_address_we_cannot_use_is_said_in_the_portals_frame(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    endpoint: str,
) -> None:
    net.endpoint[BOX] = endpoint
    await install(app, net, BOX)
    page = await open_app(frame(app), net, BOX)
    assert page.status_code == 403 and "публичное имя" in page.text
    assert f"frame-ancestors https://{BOX};" in page.headers["content-security-policy"]
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []
    assert sent_to(net, BOX) == [] and sent_to(net, "10.0.0.7") == []


@pytest.mark.parametrize(
    "origin", [f"http://{BOX}", f"https://{BOX}:8443", "http://10.0.0.7", "https://b24.local"]
)
async def test_a_portal_open_over_http_or_on_a_port_reads_why(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    origin: str,
) -> None:
    for path in ("/b24/app", "/hooks/bitrix24/events"):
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


# --- a portal that moved ---


async def test_a_moved_portal_goes_on_at_its_new_address(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    page = await open_app(frame(app), net, NEW)  # the same member_id, no new installation
    assert page.status_code == 200
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(NEW,)]
    assert await connections(engine) == [
        (BOX, MEMBER[BOX], "reauth_required"),
        (NEW, MEMBER[BOX], "active"),
    ]
    before = len(sent_to(net, BOX))
    await sweep(app.state.store, app.state.connectors)
    assert len(sent_to(net, BOX)) == before  # nothing of the portal goes to the address it has left
    assert len(await connections(engine)) == 2


async def test_the_address_a_portal_has_left_cannot_have_its_data_erased(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """Nobody has opened the application at the new address yet, and the old name belongs to somebody else,
    who says that the application is not there. The token server says where the portal is."""
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    for token, (portal, user) in list(net.grants.items()):
        if portal == BOX:
            net.grants[token] = (NEW, user)

    def stranger(request: httpx.Request) -> httpx.Response:
        if request.url.host == BOX:
            return httpx.Response(401, json={"error": "APPLICATION_NOT_FOUND"})
        return httpx.Response(200, json={"result": {"INSTALLED": True}})

    net.portal_says = stranger
    await uninstall(app, BOX)
    assert await rows(engine, "SELECT member_id, portal FROM bitrix24_installs") == [(MEMBER[BOX], NEW)]
    assert len(await connections(engine)) == 1
    await sweep(app.state.store, app.state.connectors)
    assert len(await connections(engine)) == 1


class Reusable(dict[str, tuple[str, str]]):
    """Refresh tokens of a token server that does not spend them."""

    def pop(self, key: str, default: Any = None) -> Any:
        return self.get(key, default)


async def an_hour_later(app: FastAPI) -> None:  # noqa: F811
    """The access tokens of the connections are out of date: what a round usually finds."""
    store = app.state.store
    async with store._sessions.begin() as session:
        for (conn_id,) in (await session.execute(text("SELECT id FROM crm_connections"))).all():
            row = await store._row(session, conn_id, None, lock=True)
            past = {"expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
            store._seal(row, store._open(row) | past)


@pytest.mark.parametrize("spent", [True, False], ids=["single-use keys", "reusable keys"])
@pytest.mark.parametrize("old", [True, False], ids=["key an hour old", "key fresh"])
async def test_a_round_that_finds_the_portal_moved_keeps_its_data_and_its_key(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    old: bool,
    spent: bool,
) -> None:
    """The exchange of a round itself learns the new address: the key it has used, single-use or not, must not
    leave the old address as the only one to ask."""
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    grants = {t: (NEW if portal == BOX else portal, user) for t, (portal, user) in net.grants.items()}
    net.grants = grants if spent else Reusable(grants)

    def stranger(request: httpx.Request) -> httpx.Response:
        if request.url.host == BOX:
            return httpx.Response(401, json={"error": "APPLICATION_NOT_FOUND"})
        return httpx.Response(200, json={"result": {"INSTALLED": True}})

    net.portal_says = stranger
    if old:
        await an_hour_later(app)
    for _ in range(3):
        await sweep(app.state.store, app.state.connectors)
        assert await connections(engine) == [(BOX, MEMBER[BOX], "reauth_required")]
        assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(NEW,)]
    asked_old = [r for r in sent_to(net, BOX) if r.url.path.endswith(("crm.deal.list.json", "app.info.json"))]
    assert len(asked_old) == (0 if old else 1)  # nothing goes there once the server has named the new one


async def test_a_portal_at_an_address_we_cannot_ask_is_not_erased(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """It moved to http://. The strict case: every exchange spends a key. The old name says "gone"."""
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    alive = {t for t, (portal, _) in net.grants.items() if portal == BOX}

    def server(request: httpx.Request) -> httpx.Response:
        sent = request.url.params["refresh_token"]
        if sent not in alive:
            return httpx.Response(400, json={"error": "invalid_grant"})
        alive.discard(sent)
        alive.add(f"{sent}+")
        return httpx.Response(
            200,
            json={
                "access_token": f"AT-{sent}",
                "refresh_token": f"{sent}+",
                "expires_in": 3600,
                "member_id": MEMBER[BOX],
                "client_endpoint": "http://b24.example.com/rest/",
            },
        )

    net.server_says = server
    net.portal_says = lambda request: httpx.Response(401, json={"error": "APPLICATION_NOT_FOUND"})
    await an_hour_later(app)
    for _ in range(3):
        await sweep(app.state.store, app.state.connectors)
        assert await connections(engine) == [(BOX, MEMBER[BOX], "reauth_required")]


# --- several people of one portal: whose key is asked first must not matter ---


def gone_from_the_old_address(request: httpx.Request) -> httpx.Response:
    if request.url.host == BOX:
        return httpx.Response(401, json={"error": "APPLICATION_NOT_FOUND"})
    return httpx.Response(200, json={"result": {"INSTALLED": True}})


async def staff(app: FastAPI, net: B24Net, engine: AsyncEngine, n: int, *, alive: str) -> None:  # noqa: F811
    """``n`` employees with the application open at BOX. All keys but one are dead, and the one that lives is
    the last to be asked."""
    await install(app, net, BOX)
    for user in range(1, n + 1):
        await open_app(frame(app), net, BOX, user=str(user))
    await opened_last(engine, alive)
    net.grants = {t: g for t, g in net.grants.items() if g[1] == alive}


async def opened_last(engine: AsyncEngine, user: str) -> None:
    """This employee opened the application a day before the others."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE crm_connections SET meta = jsonb_set(meta, '{opened}', to_jsonb(cast(:at AS int)))"
                " WHERE meta->>'user' = :user"
            ),
            {"at": int(datetime.now(UTC).timestamp()) - 86400, "user": user},
        )


def move(net: B24Net) -> None:  # noqa: F811
    net.grants = {t: (NEW, user) for t, (_, user) in net.grants.items()}
    net.portal_says = gone_from_the_old_address


@pytest.mark.parametrize("people", [2, 8])
@pytest.mark.parametrize("how", ["removal", "round", "round, keys an hour old"])
async def test_a_dead_key_does_not_speak_for_a_portal_another_key_of_which_lives(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    how: str,
    people: int,
) -> None:
    """The portal has moved, its old name says that the application is not there. The key that lives knows the
    new address, however many dead ones come before it."""
    await staff(app, net, engine, people, alive="1")
    move(net)
    if how == "removal":
        await uninstall(app, BOX)
    if "hour" in how:
        await an_hour_later(app)
    await sweep(app.state.store, app.state.connectors)
    assert len(await connections(engine)) == people
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(NEW,)]


async def test_a_living_key_of_a_portal_we_cannot_ask_outweighs_the_dead_ones(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    await staff(app, net, engine, 2, alive="1")
    net.endpoint[BOX] = f"http://{BOX}/rest/"
    net.portal_says = gone_from_the_old_address
    await an_hour_later(app)
    for _ in range(3):
        await sweep(app.state.store, app.state.connectors)
        assert len(await connections(engine)) == 2


@pytest.mark.parametrize("known", [True, False], ids=["the token server knows", "only the copy knows"])
@pytest.mark.parametrize("how", ["removal", "round"])
async def test_a_removal_from_an_old_copy_leaves_the_portal_that_goes_on(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    how: str,
    known: bool,
) -> None:
    """The company goes on at NEW; at BOX an old copy of the portal still runs, with the same ``member_id``.
    The application was opened in the copy last and then removed from it. The key of the copy is asked first."""
    await install(app, net, NEW)
    await open_app(frame(app), net, NEW, user="1")
    await open_app(frame(app), net, BOX, user="2")
    if known:
        net.away.add(BOX)
        net.server_away = httpx.Response(401, json={"error": "NOT_INSTALLED"})
    net.portal_says = gone_from_the_old_address
    if how == "removal":
        await uninstall(app, BOX)
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors)
        assert (NEW, MEMBER[NEW]) in {(at, account) for at, account, _ in await connections(engine)}
    page = await open_app(frame(app), net, NEW, user="1")
    assert page.status_code == 200


async def test_a_removal_from_an_old_copy_waits_for_a_portal_we_cannot_ask(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """The portal that goes on has moved to http://: its key lives, and says neither yes nor no."""
    await install(app, net, NEW)
    await open_app(frame(app), net, NEW, user="1")
    await open_app(frame(app), net, BOX, user="2")
    net.endpoint[NEW] = f"http://{NEW}/rest/"
    net.portal_says = lambda request: httpx.Response(401, json={"error": "expired_token"})
    net.away.add(BOX)
    net.server_away = httpx.Response(401, json={"error": "NOT_INSTALLED"})
    await uninstall(app, BOX)
    for _ in range(2):
        await sweep(app.state.store, app.state.connectors)
        assert len(await connections(engine)) == 2


async def test_a_removal_is_found_with_more_keys_than_are_tried(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bitrix24_app, "KEYS_TRIED", 3)
    net.server_away = httpx.Response(401, json={"error": "NOT_INSTALLED"})
    await staff(app, net, engine, 4, alive="1")
    await removed(app, net, BOX)
    assert await connections(engine) == []


async def test_more_dead_keys_than_are_tried_prove_nothing(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bitrix24_app, "KEYS_TRIED", 3)
    await staff(app, net, engine, 4, alive="1")
    move(net)
    await uninstall(app, BOX)
    assert len(await connections(engine)) == 4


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
    net.server_away = server_says
    await staff(app, net, engine, 8, alive="1")
    await removed(app, net, BOX)
    assert await connections(engine) == []
    assert await rows(engine, "SELECT member_id FROM bitrix24_installs") == []


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(429, json={"error": "QUERY_LIMIT_EXCEEDED"}),
        httpx.Response(403, text="<html>Forbidden</html>"),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(400, json={"error": "wrong_client"}),
        httpx.Response(400, json={"error": "invalid_client"}),
        httpx.Response(503),
    ],
    ids=["too many requests", "forbidden", "maintenance", "our id refused", "our secret refused", "down"],
)
async def test_a_refusal_that_is_not_of_the_key_does_not_make_it_a_dead_one(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
    answer: httpx.Response,
) -> None:
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    move(net)
    net.server_says = lambda request: answer
    await uninstall(app, BOX)
    assert len(await connections(engine)) == 1
    net.server_says = None
    await sweep(app.state.store, app.state.connectors)
    assert len(await connections(engine)) == 1
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(NEW,)]


async def test_a_key_of_a_portal_registered_anew_is_kept_and_not_called_dead(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """The token server names another ``member_id`` for it. Thrown away, the key would look dead in the next
    round, and the old address would be believed."""
    await install(app, net, BOX)
    await open_app(frame(app), net, BOX)
    net.grants = {t: (EVIL, user) for t, (_, user) in net.grants.items()}
    net.portal_says = gone_from_the_old_address
    await an_hour_later(app)
    for _ in range(3):
        await sweep(app.state.store, app.state.connectors)
        assert await connections(engine) == [(BOX, MEMBER[BOX], "reauth_required")]
    assert not sent_to(net, EVIL)


async def test_the_word_of_an_address_the_portal_left_meanwhile_does_not_count(
    app: FastAPI,  # noqa: F811
    net: B24Net,  # noqa: F811
    engine: AsyncEngine,
) -> None:
    """Every key is dead, and the old address is slow to answer. Somebody opens the application at the new one
    before it says that there is none."""
    await staff(app, net, engine, 1, alive="nobody")
    asked, go = asyncio.Event(), asyncio.Event()

    async def slowly(request: httpx.Request) -> httpx.Response:
        asked.set()
        await go.wait()
        return gone_from_the_old_address(request)

    def says(request: httpx.Request) -> Any:
        return slowly(request) if request.url.host == BOX else gone_from_the_old_address(request)

    net.portal_says = says
    event = asyncio.create_task(uninstall(app, BOX))
    async with asyncio.timeout(10):
        await asked.wait()
        assert (await open_app(frame(app), net, NEW, user="2")).status_code == 200
        go.set()
        await event
    assert await rows(engine, "SELECT portal FROM bitrix24_installs") == [(NEW,)]
    assert (await open_app(frame(app), net, NEW, user="2")).status_code == 200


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
    first, second = MEMBER[BOX], "f" * 32
    browser = frame(app)
    await install(app, net, BOX)
    old_page = await open_app(browser, net, BOX)
    ((old_id,),) = await rows(engine, "SELECT id FROM crm_connections")
    assert str(old_id) in old_page.text
    monkeypatch.setitem(MEMBER, BOX, second)
    if not known:
        net.grants.clear()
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
