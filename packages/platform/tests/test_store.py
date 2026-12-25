import asyncio
import base64
import gc
import socket
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from alnuzum_crm import bitrix24, netguard
from alnuzum_crm.errors import CrmAuthError
from alnuzum_crm.tokens import TokenSet
from alnuzum_crm.types import CrmKind
from alnuzum_platform.crypto import Keyring, SecretError
from alnuzum_platform.db import make_sessionmaker
from alnuzum_platform.models import CrmConnection
from alnuzum_platform.store import ConnectionDisabled, ConnectionNotFound, ConnectionStore, SealedColumn

SOON = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()
LATER = (datetime.now(UTC) + timedelta(hours=20)).isoformat()


def amo_secrets(access: str = "access-1", refresh: str = "refresh-1", expires: str = SOON) -> dict[str, str]:
    return {"access_token": access, "refresh_token": refresh, "expires_at": expires}


async def test_secret_is_stored_encrypted(store: ConnectionStore, engine: AsyncEngine) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets("plain-access-token"))
    assert info.endpoint == "acme.amocrm.ru"
    async with engine.connect() as conn:
        raw = (await conn.execute(text("SELECT secret, key_id FROM crm_connections"))).one()
    assert b"plain-access-token" not in raw.secret
    assert raw.key_id == "k2"
    assert (await store.secrets(info.id))["access_token"] == "plain-access-token"
    assert "plain-access-token" not in repr(info)


async def test_owner_sees_only_own_connections(store: ConnectionStore) -> None:
    mine = await store.create("acme", CrmKind.KOMMO, "acme.kommo.com", {"access_token": "t"})
    await store.create("other", CrmKind.KOMMO, "other.kommo.com", {"access_token": "t"})
    assert [c.id for c in await store.list("acme")] == [mine.id]
    assert (await store.get(mine.id, "acme")).crm is CrmKind.KOMMO
    with pytest.raises(ConnectionNotFound):
        await store.get(mine.id, "other")
    with pytest.raises(ConnectionNotFound):
        await store.disable(mine.id, "other")


async def test_secret_blob_swapped_between_rows_does_not_decrypt(
    store: ConnectionStore, engine: AsyncEngine
) -> None:
    a = await store.create("acme", CrmKind.AMOCRM, "a", amo_secrets("token-a"))
    b = await store.create("acme", CrmKind.AMOCRM, "b", amo_secrets("token-b"))
    async with engine.begin() as conn:
        blob = (
            await conn.execute(text("SELECT secret FROM crm_connections WHERE id = :i"), {"i": a.id})
        ).scalar_one()
        await conn.execute(update(CrmConnection).where(CrmConnection.id == b.id).values(secret=blob))
    with pytest.raises(SecretError):
        await store.secrets(b.id)


async def test_disable_erases_the_secret(store: ConnectionStore, engine: AsyncEngine) -> None:
    info = await store.create(
        "acme", CrmKind.BITRIX24, "", {"webhook_url": "https://acme.bitrix24.ru/rest/1/abcdef123456/"}
    )
    assert info.endpoint == "acme.bitrix24.ru"
    await store.disable(info.id, "acme")
    async with engine.connect() as conn:
        row = (await conn.execute(text("SELECT status, secret, disabled_at FROM crm_connections"))).one()
    assert row.status == "disabled"
    assert row.secret is None
    assert row.disabled_at is not None
    with pytest.raises(ConnectionDisabled):
        await store.secrets(info.id)


@pytest.mark.parametrize(
    ("crm", "endpoint", "secrets", "error"),
    [
        (CrmKind.AMOCRM, "evil.example.com", {"access_token": "t"}, "account domain"),
        (CrmKind.KOMMO, "acme.amocrm.ru", {"access_token": "t"}, "account domain"),
        (CrmKind.BITRIX24, "", {"webhook_url": "https://b24.internal/rest/1/abcdef123456/"}, "Bitrix24"),
        (
            CrmKind.ZOHO,
            "https://evil.example.com",
            {**amo_secrets(), "accounts_server": "https://accounts.zoho.com"},
            "Zoho",
        ),
        (
            CrmKind.ZOHO,
            "https://www.zohoapis.com",
            {**amo_secrets(), "accounts_server": "https://evil.example.com"},
            "Zoho",
        ),
        (CrmKind.ODOO, "http://odoo.example.com", {"database": "d", "login": "l", "api_key": "k"}, "https"),
        (CrmKind.AMOCRM, "acme", {"access_token": "t", "webhook_url": "x"}, "secrets need"),
        (CrmKind.AMOCRM, "acme", {"access_token": ""}, "non-empty"),
        (CrmKind.AMOCRM, "acme", {"access_token": "t", "expires_at": "tomorrow"}, "ISO"),
    ],
)
async def test_create_refuses_foreign_addresses(
    store: ConnectionStore, crm: CrmKind, endpoint: str, secrets: dict[str, str], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        await store.create("acme", crm, endpoint, secrets)


async def test_odoo_on_a_private_address_is_refused(
    store: ConnectionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dns(monkeypatch, "10.0.0.8")
    with pytest.raises(ValueError, match="non-public"):
        await store.create(
            "acme",
            CrmKind.ODOO,
            "https://odoo.internal.example",
            {"database": "d", "login": "l", "api_key": "k"},
        )


async def test_odoo_on_a_public_address_is_stored(
    store: ConnectionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dns(monkeypatch, "93.184.215.14")
    info = await store.create(
        "acme", CrmKind.ODOO, "https://Odoo.Example.com/", {"database": "d", "login": "l", "api_key": "k"}
    )
    assert info.endpoint == "https://odoo.example.com"


APP_KEYS = {
    "access_token": "a",
    "refresh_token": "r",
    "expires_at": "2027-01-01T00:00:00+00:00",
    "member_id": "a" * 32,
}


@pytest.mark.parametrize(
    ("endpoint", "secrets"),
    [("", {"webhook_url": "https://B24.example.com/rest/1/abcdef123456/"}), ("b24.example.com", APP_KEYS)],
)
async def test_a_self_hosted_portal_is_looked_up_when_it_is_saved(
    store: ConnectionStore, monkeypatch: pytest.MonkeyPatch, endpoint: str, secrets: dict[str, str]
) -> None:
    fake_dns(monkeypatch, "93.184.215.14")
    info = await store.create("acme", CrmKind.BITRIX24, endpoint, secrets)
    assert info.endpoint == "b24.example.com"
    for inside in ("10.0.0.7", "127.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.7", "64:ff9b::a00:7"):
        fake_dns(monkeypatch, inside)
        with pytest.raises(ValueError, match="non-public"):
            await store.create("acme", CrmKind.BITRIX24, endpoint, secrets)


async def test_a_cloud_portal_is_saved_without_a_look_at_its_name(
    store: ConnectionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is the vendor's: a name server that fails for a moment refuses nobody."""
    monkeypatch.setattr(bitrix24, "resolve_public", None)
    assert (await store.create("acme", CrmKind.BITRIX24, "acme.bitrix24.kz", APP_KEYS)).status == "active"


def fake_dns(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    """Hosts of the test (Odoo, a self-hosted Bitrix24) resolve to ``ip``; everything else (the database) as
    usual."""
    real = netguard.look_up

    async def fake(host: Any, port: Any, *a: Any, **kw: Any) -> list[Any]:
        if str(host).startswith(("odoo.", "b24.")):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        return await real(host, port, *a, **kw)

    monkeypatch.setattr(netguard, "look_up", fake)


class CountingRefresher:
    def __init__(self, delay: float = 0.05) -> None:
        self.calls = 0
        self.delay = delay

    async def __call__(self, tokens: TokenSet) -> TokenSet:
        self.calls += 1
        await asyncio.sleep(self.delay)
        n = int(tokens.refresh_token.rsplit("-", 1)[1]) + 1
        return TokenSet(f"access-{n}", f"refresh-{n}", datetime.now(UTC) + timedelta(hours=24))


async def test_concurrent_refresh_in_one_process_spends_the_refresh_token_once(
    store: ConnectionStore,
) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())
    refresher = CountingRefresher()
    results = await asyncio.gather(*(store.refresh_tokens(info.id, "access-1", refresher) for _ in range(5)))
    assert refresher.calls == 1
    assert {r.access_token for r in results} == {"access-2"}
    assert (await store.secrets(info.id))["refresh_token"] == "refresh-2"


async def test_concurrent_refresh_across_processes_uses_the_row_lock(
    store: ConnectionStore, migrated: str, keyring: Keyring
) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())
    other_engine = create_async_engine(migrated)
    other = ConnectionStore(make_sessionmaker(other_engine), keyring)  # its own in-process locks
    refresher = CountingRefresher(delay=0.2)
    try:
        a, b = await asyncio.gather(
            store.refresh_tokens(info.id, "access-1", refresher),
            other.refresh_tokens(info.id, "access-1", refresher),
        )
    finally:
        await other_engine.dispose()
    assert refresher.calls == 1
    assert a.access_token == b.access_token == "access-2"


async def test_refused_refresh_marks_the_connection_for_reauthorisation(store: ConnectionStore) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())

    async def refused(tokens: TokenSet) -> TokenSet:
        raise CrmAuthError("refresh token revoked", crm="amocrm", status=401)

    with pytest.raises(CrmAuthError):
        await store.refresh_tokens(info.id, "access-1", refused)
    assert (await store.get(info.id, "acme")).status == "reauth_required"
    with pytest.raises(ConnectionDisabled):
        await store.secrets(info.id)


async def test_stored_token_refreshes_ahead_of_expiry_and_after_401(store: ConnectionStore) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())  # expires in 10 s
    refresher = CountingRefresher(delay=0)
    source = store.token_source(info.id, refresher)
    assert await source.token() == "access-2"
    assert await source.token() == "access-2"
    assert await source.refresh("access-2") == "access-3"
    assert refresher.calls == 2
    assert str(info.id) in repr(source)


async def test_stored_token_without_refresher(store: ConnectionStore) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", {"access_token": "long-lived"})
    source = store.token_source(info.id, None)
    assert await source.token() == "long-lived"
    with pytest.raises(CrmAuthError):
        await source.refresh("long-lived")


async def test_rotate_keys(store: ConnectionStore, engine: AsyncEngine) -> None:
    old = ConnectionStore(make_sessionmaker(engine), Keyring([("k1", b"\x01" * 32)]))
    info = await old.create("acme", CrmKind.AMOCRM, "acme", amo_secrets("rotated", expires=LATER))
    assert (await store.rotate_keys()).done == 1
    again = await store.rotate_keys()
    assert again.done == 0 and again.ok
    only_new = ConnectionStore(make_sessionmaker(engine), Keyring([("k2", b"\x02" * 32)]))
    assert (await only_new.secrets(info.id))["access_token"] == "rotated"


async def test_after_rotation_and_the_old_key_gone_everything_sealed_opens(
    engine: AsyncEngine, migrated: str
) -> None:
    """README: rotate-keys, then k1 leaves SECRET_KEYS. Every value the old key sealed must open with the new
    one alone: CRM secrets, the amoCRM keys of an OAuth window, contract runs and standards, mail runs and
    win-back scans (the solutions declare their sealed columns)."""
    from alnuzum_contracts.store import ContractRun, ContractStandard, Seal
    from alnuzum_mail.store import MailRun

    from alnuzum_platform import cli
    from alnuzum_winback.store import WinbackScan

    k1, k2 = b"\x01" * 32, b"\x02" * 32
    both = f"k2:{base64.b64encode(k2).decode()},k1:{base64.b64encode(k1).decode()}"
    maker = make_sessionmaker(engine)
    old = ConnectionStore(maker, Keyring([("k1", k1)]))
    info = await old.create("acme", CrmKind.AMOCRM, "acme", amo_secrets("rotated", expires=LATER))
    state = await old.create_state("acme", CrmKind.AMOCRM, "ru")
    assert await old.attach_client(state, "client-id", "client-secret")
    seal = Seal(Keyring([("k1", k1)]))
    ids = {kind: uuid.uuid4() for kind in ("run", "standard", "mail", "winback")}
    run = {"owner": "acme", "ip_key": "ip", "connection_id": info.id, "crm": "amocrm", "demo": False}
    async with maker.begin() as s:
        s.add(
            ContractRun(
                id=ids["run"],
                standard="demo:x",
                status="ready",
                erase_after=False,
                sealed=seal.close({"run": 1}, ids["run"], "run"),
                **run,
            )
        )
        s.add(
            ContractStandard(
                id=ids["standard"],
                owner="acme",
                connection_id=info.id,
                side="buyer",
                clauses=1,
                sealed=seal.close(["clause"], ids["standard"], "standard"),
            )
        )
        s.add(
            MailRun(
                id=ids["mail"],
                status="ready",
                erase_after=False,
                sealed=seal.close({"mail": 1}, ids["mail"], "mail"),
                **run,
            )
        )
        s.add(WinbackScan(id=ids["winback"], status="ready", sealed=seal.close({"scan": 1}, ids["winback"], "winback"),
                          **run))  # fmt: skip
    try:
        first = await cli.rotate(migrated, both)
        assert first.done == 6 and first.ok, first
        assert (await cli.rotate(migrated, both)).done == 0
        new = Seal(Keyring([("k2", k2)]))

        async def opened(model: Any, kind: str) -> Any:
            async with maker() as s:
                row: Any = await s.get(model, ids[kind])
            return new.open(row.sealed, ids[kind], kind)

        assert await opened(ContractRun, "run") == {"run": 1}
        assert await opened(ContractStandard, "standard") == ["clause"]
        assert await opened(MailRun, "mail") == {"mail": 1}
        assert await opened(WinbackScan, "winback") == {"scan": 1}
        only_new = ConnectionStore(maker, Keyring([("k2", k2)]))
        assert (await only_new.secrets(info.id))["access_token"] == "rotated"
        client = (await only_new.consume_state(state, "acme", CrmKind.AMOCRM))[1]
        assert client == {"client_id": "client-id", "client_secret": "client-secret"}
    finally:
        async with engine.begin() as conn:
            for table in (
                "contract_runs",
                "contract_standards",
                "mail_runs",
                "winback_scans",
                "oauth_states",
            ):
                await conn.execute(text(f"DELETE FROM {table}"))  # noqa: S608 - our own table names


async def test_a_value_that_does_not_open_is_named_and_the_rest_go_on(engine: AsyncEngine) -> None:
    """One broken value (sealed for another row) does not stop the rotation: it is named by table and row,
    never by value, the others are re-encrypted, and what is left under the old key is counted, also in a
    column nobody declared."""
    from alnuzum_contracts.store import ContractRun, ContractStandard, Seal

    k1 = Keyring([("k1", b"\x01" * 32)])
    maker = make_sessionmaker(engine)
    info = await ConnectionStore(maker, k1).create("acme", CrmKind.AMOCRM, "acme", amo_secrets(expires=LATER))
    good, bad, std = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    seal = Seal(k1)
    run = {"owner": "acme", "ip_key": "ip", "connection_id": info.id, "crm": "amocrm", "demo": False}
    async with maker.begin() as s:
        for rid, aad_of in ((good, good), (bad, uuid.uuid4())):
            s.add(ContractRun(id=rid, standard="demo:x", status="ready", erase_after=False,
                              sealed=seal.close({"secret": "PLAIN"}, aad_of, "run"), **run))  # fmt: skip
        s.add(ContractStandard(id=std, owner="acme", connection_id=info.id, side="buyer", clauses=1,
                               sealed=seal.close(["c"], std, "standard")))  # fmt: skip
    store = ConnectionStore(maker, Keyring([("k2", b"\x02" * 32), ("k1", b"\x01" * 32)]))
    try:
        result = await store.rotate_keys([SealedColumn("contract_runs", "sealed", "run:{id}")])
        assert result.done == 2 and result.broken == [f"contract_runs:{bad}"] and not result.ok
        assert result.left == {"contract_runs.sealed": 1, "contract_standards.sealed": 1}
        assert "PLAIN" not in repr(result)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM contract_runs"))
            await conn.execute(text("DELETE FROM contract_standards"))


def test_a_sealed_column_is_a_plain_sql_name() -> None:
    with pytest.raises(ValueError, match="plain SQL name"):
        SealedColumn("runs; DROP TABLE crm_connections", "sealed", "run:{id}")


async def test_unknown_connection(store: ConnectionStore) -> None:
    with pytest.raises(ConnectionNotFound):
        await store.secrets(uuid.uuid4())


async def test_adapter_on_a_stored_connection_refreshes_after_401(store: ConnectionStore) -> None:
    """Store and adapter together: a refused token is refreshed once, saved, and the call repeated."""
    import httpx

    from alnuzum_crm.amocrm import AmoCRM
    from alnuzum_crm.types import CompanyIn

    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets("access-1", "refresh-1", LATER))
    refresher = CountingRefresher(delay=0)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer access-1":
            return httpx.Response(401, json={"title": "Unauthorized"})
        return httpx.Response(204)

    crm = AmoCRM(
        "acme", store.token_source(info.id, refresher), rate=1000, transport=httpx.MockTransport(handler)
    )
    async with crm:
        assert await crm.find_company(CompanyIn("Acme")) is None
    assert seen[:2] == ["Bearer access-1", "Bearer access-2"]
    assert refresher.calls == 1
    assert (await store.secrets(info.id))["refresh_token"] == "refresh-2"


# --- an exchange of tokens begun is finished ---


async def test_a_caller_out_of_time_does_not_lose_the_new_token(store: ConnectionStore) -> None:
    """The CRM has spent the old refresh token by then: without the write the connection would be dead."""
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())
    refresher = CountingRefresher(delay=0.3)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await store.refresh_tokens(info.id, "access-1", refresher)
    # the lock is still held: whoever comes now waits for the same exchange and takes its result
    assert (await store.refresh_tokens(info.id, "access-1", refresher)).access_token == "access-2"
    assert refresher.calls == 1
    assert (await store.secrets(info.id))["refresh_token"] == "refresh-2"
    assert (await store.get(info.id, "acme")).status == "active"
    assert await store.exchanges_over(0)


async def test_a_caller_that_gave_up_waiting_begins_no_exchange(store: ConnectionStore) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())
    refresher = CountingRefresher(delay=0.3)
    first = asyncio.create_task(store.refresh_tokens(info.id, "access-1", refresher))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(store.refresh_tokens(info.id, "access-1", refresher))
    await asyncio.sleep(0.05)
    second.cancel()
    assert (await first).access_token == "access-2"
    assert (await store.refresh_tokens(info.id, "access-2", refresher)).access_token == "access-3"


async def test_an_exchange_nobody_waits_for_may_fail(
    store: ConnectionStore, caplog: pytest.LogCaptureFixture
) -> None:
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())

    async def refused(tokens: TokenSet) -> TokenSet:
        await asyncio.sleep(0.2)
        raise CrmAuthError("refresh token revoked", crm="amocrm", status=401)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await store.refresh_tokens(info.id, "access-1", refused)
    assert not await store.exchanges_over(0.01, info.id)
    assert await store.exchanges_over(0, uuid.uuid4())  # of another connection: none
    assert await store.exchanges_over(5)
    assert (await store.get(info.id, "acme")).status == "reauth_required"
    gc.collect()
    assert not caplog.records  # nor "Task exception was never retrieved"


async def test_two_exchanges_of_one_connection_both_let_their_locks_go(store: ConnectionStore) -> None:
    """A lock dropped as the least recently used while somebody waits for it: two exchanges at once, which the
    lock of the row puts in order."""
    info = await store.create("acme", CrmKind.AMOCRM, "acme", amo_secrets())
    refresher = CountingRefresher(delay=0.2)
    first = asyncio.create_task(store.refresh_tokens(info.id, "access-1", refresher))
    await asyncio.sleep(0.05)
    store._locks.clear()
    second = asyncio.create_task(store.refresh_tokens(info.id, "access-1", refresher))
    await asyncio.sleep(0.05)
    assert not await store.exchanges_over(0.01, info.id)
    assert (await first).access_token == (await second).access_token == "access-2"
    assert refresher.calls == 1 and await store.exchanges_over(0)
    async with asyncio.timeout(5):
        assert (await store.refresh_tokens(info.id, "access-2", refresher)).access_token == "access-3"
