"""Every route but /health needs the admin token; answers never carry secrets."""

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from alnuzum_crm.tokens import TokenSet
from alnuzum_crm.types import CrmKind
from alnuzum_platform import api
from alnuzum_platform.api import create_app, sweep
from alnuzum_platform.config import Settings
from alnuzum_platform.crypto import Keyring
from alnuzum_platform.db import POOL_OVERFLOW, POOL_SIZE, make_engine, make_sessionmaker
from alnuzum_platform.store import ConnectionStore
from alnuzum_platform.web.connectors import Connectors

KEYS = "k1:" + base64.b64encode(b"\x01" * 32).decode()
TOKEN = "admin-token-for-tests-0123456789abcdef"
WEBHOOK = "https://acme.bitrix24.ru/rest/1/abcdef123456/"


@pytest.fixture
async def client(engine: object, migrated: str) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(Settings(database_url=migrated, secret_keys=KEYS, admin_token=TOKEN))
    async with _client(app) as c:
        yield c


def _client(app: FastAPI) -> "_Ctx":
    return _Ctx(app)


class _Ctx:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __aenter__(self) -> httpx.AsyncClient:
        self.lifespan = self.app.router.lifespan_context(self.app)
        await self.lifespan.__aenter__()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        return self.client

    async def __aexit__(self, *exc: object) -> None:
        await self.client.aclose()
        await self.lifespan.__aexit__(None, None, None)


AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = [
    ("GET", "/connections?owner=acme"),
    ("POST", "/connections"),
    ("POST", "/connections/00000000-0000-0000-0000-000000000000/disable?owner=acme"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}, {"Authorization": "Bearer "}]
)
async def test_routes_without_the_token_are_401(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str]
) -> None:
    resp = await client.request(method, path, headers=headers, json={})
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"


async def test_short_admin_token_closes_the_api(migrated: str) -> None:
    short = "x" * 31
    app = create_app(Settings(database_url=migrated, secret_keys=KEYS, admin_token=short))
    async with _client(app) as client:
        resp = await client.get(
            "/connections", params={"owner": "acme"}, headers={"Authorization": f"Bearer {short}"}
        )
    assert resp.status_code == 401


@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_empty_admin_token_closes_the_api(migrated: str, method: str, path: str) -> None:
    app = create_app(Settings(database_url=migrated, secret_keys=KEYS, admin_token=""))
    async with _client(app) as c:
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer"}):
            assert (await c.request(method, path, headers=headers, json={})).status_code == 401


async def test_create_list_disable(client: httpx.AsyncClient) -> None:
    body = {"owner": "acme", "crm": "bitrix24", "label": "main", "secrets": {"webhook_url": WEBHOOK}}
    created = await client.post("/connections", json=body, headers=AUTH)
    assert created.status_code == 201
    assert "abcdef123456" not in created.text
    assert "secret" not in created.json()
    conn_id = created.json()["id"]
    listed = await client.get("/connections?owner=acme", headers=AUTH)
    assert [c["id"] for c in listed.json()] == [conn_id]
    assert "abcdef123456" not in listed.text
    assert (await client.get("/connections?owner=other", headers=AUTH)).json() == []
    assert (await client.post(f"/connections/{conn_id}/disable?owner=other", headers=AUTH)).status_code == 404
    assert (await client.post(f"/connections/{conn_id}/disable?owner=acme", headers=AUTH)).status_code == 204
    assert (await client.get("/connections?owner=acme", headers=AUTH)).json()[0]["status"] == "disabled"


@pytest.mark.parametrize(
    "body",
    [
        {
            "owner": "acme",
            "crm": "bitrix24",
            "secrets": {"webhook_url": "https://evil.example.com/rest/1/abcdef123456/"},
        },
        {
            "owner": "acme",
            "crm": "odoo",
            "endpoint": "https://127.0.0.1",
            "secrets": {"database": "d", "login": "l", "api_key": "k"},
        },
        {"owner": "acme", "crm": "amocrm", "endpoint": "evil.example.com", "secrets": {"access_token": "t"}},
    ],
)
async def test_foreign_addresses_are_422(client: httpx.AsyncClient, body: dict[str, object]) -> None:
    assert (await client.post("/connections", json=body, headers=AUTH)).status_code == 422


async def test_without_secret_keys_the_api_is_503(migrated: str) -> None:
    app = create_app(Settings(database_url=migrated, admin_token=TOKEN))
    async with _client(app) as c:
        assert (await c.get("/connections?owner=acme", headers=AUTH)).status_code == 503


async def test_a_round_leaves_the_pages_their_database_connections(
    migrated: str, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow token server and more connections than the pool: each refresh of tokens holds a database
    connection until it answers. Checks out of time leave their exchanges running, which hold them too."""
    asked = 0

    async def slow(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        if request.url.path != "/oauth2/access_token":
            return httpx.Response(200, json={"id": 1, "name": "x", "subdomain": "x"})
        asked += 1
        await asyncio.sleep(0.8)
        token = json.loads(request.content)["refresh_token"]
        fresh = {"access_token": f"A{token}", "refresh_token": f"N{token}", "expires_in": 86400}
        return httpx.Response(200, json=fresh)

    monkeypatch.setattr(api, "CHECK_TIME", 0.5)  # every check is cut in the middle of its exchange
    site = make_engine(migrated)  # the pool of the service
    store = ConnectionStore(make_sessionmaker(site), Keyring.from_env(KEYS))
    total = POOL_SIZE + POOL_OVERFLOW
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    for i in range(total + 2):
        keys = {"access_token": f"a{i}", "refresh_token": f"r{i}", "expires_at": past}
        keys |= {"client_id": "c", "client_secret": "s"}
        await store.create(f"s{i}", CrmKind.AMOCRM, f"acme{i}.amocrm.ru", keys, account=f"acc{i}")
    settings = Settings(database_url=migrated, secret_keys=KEYS)
    task = asyncio.create_task(sweep(store, Connectors(settings, transport=httpx.MockTransport(slow))))
    try:
        held = []
        for _ in range(12):
            await asyncio.sleep(0.15)
            held.append(site.pool.checkedout())  # type: ignore[attr-defined]
            async with asyncio.timeout(0.5), site.connect() as conn:
                await conn.execute(text("SELECT 1"))
        assert max(held) <= total // 2, held
        await task
        assert asked == total + 2
        async with site.connect() as conn:
            states = (await conn.execute(text("SELECT DISTINCT status FROM crm_connections"))).all()
        assert [tuple(r) for r in states] == [("active",)]  # no new token was lost
    finally:
        task.cancel()
        await asyncio.wait([task])
        await store.exchanges_over(5)
        await site.dispose()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM crm_connections"))


async def test_the_service_stops_after_the_exchange_under_way(migrated: str, engine: AsyncEngine) -> None:
    app = create_app(Settings(database_url=migrated, secret_keys=KEYS))
    now = datetime.now(UTC)
    old = {"access_token": "a", "refresh_token": "r", "expires_at": now.isoformat()}

    async def refresher(tokens: TokenSet) -> TokenSet:
        await asyncio.sleep(0.4)
        return TokenSet("a2", "r2", now + timedelta(hours=1))

    async with app.router.lifespan_context(app):
        info = await app.state.store.create("acme", CrmKind.AMOCRM, "acme", old)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await app.state.store.refresh_tokens(info.id, "a", refresher)
    store = ConnectionStore(make_sessionmaker(engine), Keyring.from_env(KEYS))
    assert (await store.secrets(info.id))["refresh_token"] == "r2"
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM crm_connections"))
