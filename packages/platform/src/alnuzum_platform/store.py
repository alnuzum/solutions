"""CRM connections: stored encrypted, refreshed without races, disabled for good.

Secrets of a connection (one JSON object, encrypted as a whole):

| CRM | keys |
|---|---|
| amocrm, kommo | ``access_token``; with OAuth also ``refresh_token``, ``expires_at`` (ISO 8601) |
| amocrm, external integration | also ``client_id``, ``client_secret``: its own keys in each account |
| bitrix24 | ``webhook_url`` |
| bitrix24, application | ``access_token``, ``refresh_token``, ``expires_at``, ``member_id``, ``user_id`` |
| zoho | ``access_token``, ``refresh_token``, ``expires_at``, ``accounts_server`` |
| odoo | ``database``, ``login``, ``api_key`` |

Every address that came from a user is checked before it is stored: the amoCRM/Kommo domain and
the Zoho hosts against the CRM's own domains, the Bitrix24 webhook against the cloud portals, and
the Odoo address for https and public IPs (and again on every connect, see ``netguard``), the portal of
the Bitrix24 application against the cloud portals.

A connection of the Bitrix24 application has the portal's ``member_id`` as its ``account``: the portal's
uninstall event erases exactly those, and leaves webhook connections of the same portal (``account`` is
their host) alone. Its ``meta["opened"]`` (epoch seconds) is the last time the portal opened the application
page for it: a removal that comes late is told from the installation after it by that time.
"""

import asyncio
import hashlib
import hmac
import json
import re
import secrets as _secrets
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alnuzum_crm.bitrix24 import parse_webhook, portal_host
from alnuzum_crm.errors import CrmAuthError
from alnuzum_crm.netguard import check_public_url
from alnuzum_crm.oauth import ZOHO_ACCOUNTS_HOSTS, ZOHO_API_HOSTS, normalize_amo_domain, zoho_host
from alnuzum_crm.tokens import TokenSet
from alnuzum_crm.types import CrmKind
from alnuzum_platform.crypto import Keyring, SecretError
from alnuzum_platform.models import Bitrix24Install, CrmConnection, CrmWrite, OAuthState

SECRET_KEYS: dict[CrmKind, tuple[frozenset[str], frozenset[str]]] = {
    # (required, optional)
    CrmKind.AMOCRM: (
        frozenset({"access_token"}),
        frozenset({"refresh_token", "expires_at", "client_id", "client_secret"}),
    ),
    CrmKind.KOMMO: (frozenset({"access_token"}), frozenset({"refresh_token", "expires_at"})),
    CrmKind.BITRIX24: (frozenset({"webhook_url"}), frozenset()),
    CrmKind.ZOHO: (
        frozenset({"access_token", "refresh_token", "expires_at", "accounts_server"}),
        frozenset(),
    ),
    CrmKind.ODOO: (frozenset({"database", "login", "api_key"}), frozenset()),
}
#: a Bitrix24 connection made by our application instead of a webhook
BITRIX24_APP_KEYS = (
    frozenset({"access_token", "refresh_token", "expires_at", "member_id"}),
    frozenset({"user_id"}),
)

Refresher = Callable[[TokenSet], Awaitable[TokenSet]]


class ConnectionNotFound(LookupError):
    pass


class ConnectionDisabled(RuntimeError):
    """Disabled, or waiting for the user to authorise again."""


class StateInvalid(LookupError):
    """Unknown, expired, already used, or started by another session."""


class QuotaExceeded(RuntimeError):
    pass


STATE_TTL = timedelta(minutes=15)
LOCKS_KEPT = 1024


def state_hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


@dataclass(frozen=True)
class WriteInfo:
    id: uuid.UUID
    action: str
    record_id: str | None
    record_url: str | None
    ok: bool | None
    error: str | None
    created_at: datetime | None


@dataclass(frozen=True)
class ConnectionInfo:
    """What may leave the store: no secrets."""

    id: uuid.UUID
    owner: str
    crm: CrmKind
    label: str
    endpoint: str
    status: str
    access_expires_at: datetime | None
    created_at: datetime | None
    account: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    last_error: str | None = None
    checked_at: datetime | None = None

    @classmethod
    def of(cls, row: CrmConnection) -> "ConnectionInfo":
        return cls(
            row.id,
            row.owner,
            CrmKind(row.crm),
            row.label,
            row.endpoint,
            row.status,
            row.access_expires_at,
            row.created_at,
            row.account or "",
            dict(row.meta or {}),
            row.last_error,
            row.checked_at,
        )


def _aad(conn_id: uuid.UUID, crm: str) -> bytes:
    return f"crm-connection:{conn_id}:{crm}".encode()


_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


@dataclass(frozen=True)
class SealedColumn:
    """A column sealed with the platform's keys, for ``rotate-keys``: ``aad`` is the associated data of a row
    with ``{id}`` for the value of its ``key`` column, exactly as the code that seals it writes it."""

    table: str
    column: str
    aad: str
    key: str = "id"

    def __post_init__(self) -> None:
        for name in (self.table, self.column, self.key):
            if not _IDENT.match(name):
                raise ValueError(f"not a plain SQL name: {name!r}")


@dataclass(frozen=True)
class ConnectionRef:
    """A column of a solution that names a connection otherwise than ``connection_id``: ``template`` is how a
    value is made of the connection's id (``"conn:{id}"``). When a portal removes the Bitrix24 application,
    rows naming its connections there go with them."""

    table: str
    column: str
    template: str = "{id}"

    def __post_init__(self) -> None:
        for name in (self.table, self.column):
            if not _IDENT.match(name):
                raise ValueError(f"not a plain SQL name: {name!r}")
        if "{id}" not in self.template:
            raise ValueError("a template names the connection's {id}")


@dataclass
class Rotation:
    """What ``rotate_keys`` did. ``broken``: ``table:key`` of values that do not open with any listed key;
    ``left``: values still under another key than the primary, per ``table.column``; ``unloaded``: solutions
    whose code did not load, so their columns were not taken."""

    done: int = 0
    broken: list[str] = field(default_factory=list)
    left: dict[str, int] = field(default_factory=dict)
    unloaded: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.broken or self.left or self.unloaded)


@dataclass(frozen=True)
class Removal:
    """What a portal's removal event did: how many connections went, and whether it was ``late``: sent before
    the installation that stands now, so that installation stays."""

    erased: int
    late: bool = False


def _opened(row: CrmConnection) -> datetime:
    """When the portal last opened the application page for this connection."""
    stamp = (row.meta or {}).get("opened")
    return datetime.fromtimestamp(stamp, UTC) if isinstance(stamp, int) else row.created_at


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _other_key(column: str) -> str:
    """SQL: the value is a v1 envelope whose key id is not ``:kid``; a value too short or of another format is
    not one (and ``get_byte`` never reads past it)."""
    return (
        f"(CASE WHEN length({column}) >= 3 AND substring({column} from 1 for 2) = decode('7631', 'hex')"
        f" THEN substring({column} from 4 for get_byte({column}, 2)) <> :kid ELSE false END)"
    )


#: the amoCRM keys of an OAuth window, sealed by ``attach_client``
OAUTH_CLIENTS = SealedColumn("oauth_states", "client", "oauth-state:{id}", key="id_hash")


def tokens_of(secrets: dict[str, str]) -> TokenSet:
    expires = secrets.get("expires_at")
    return TokenSet(
        secrets["access_token"],
        secrets.get("refresh_token", ""),
        datetime.fromisoformat(expires) if expires else datetime.max.replace(tzinfo=UTC),
    )


async def validate(crm: CrmKind, endpoint: str, secrets: dict[str, str]) -> str:
    """The endpoint to store (normalised), or ValueError for anything that does not belong."""
    app = crm is CrmKind.BITRIX24 and "webhook_url" not in secrets
    required, optional = BITRIX24_APP_KEYS if app else SECRET_KEYS[crm]
    keys = set(secrets)
    if not required <= keys or not keys <= required | optional:
        raise ValueError(f"{crm.value} secrets need {sorted(required)} (optional {sorted(optional)})")
    if any(not isinstance(v, str) or not v for v in secrets.values()):
        raise ValueError("secret values are non-empty strings")
    if "expires_at" in secrets:
        try:
            datetime.fromisoformat(secrets["expires_at"])
        except ValueError:
            raise ValueError("expires_at is an ISO 8601 time") from None
    if crm in (CrmKind.AMOCRM, CrmKind.KOMMO):
        return normalize_amo_domain(endpoint, crm)
    if app:
        return portal_host(endpoint)
    if crm is CrmKind.BITRIX24:
        host, _ = parse_webhook(secrets["webhook_url"])
        return host
    if crm is CrmKind.ZOHO:
        zoho_host(secrets["accounts_server"], ZOHO_ACCOUNTS_HOSTS)
        return zoho_host(endpoint, ZOHO_API_HOSTS)
    return await check_public_url(endpoint)


class ConnectionStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], keyring: Keyring) -> None:
        self._sessions = sessions
        self._keyring = keyring
        # one refresh at a time per connection inside this process; least recently used locks are dropped
        self._locks: OrderedDict[uuid.UUID, asyncio.Lock] = OrderedDict()

    def _seal(self, row: CrmConnection, secrets: dict[str, str]) -> None:
        row.secret = self._keyring.encrypt(json.dumps(secrets).encode(), _aad(row.id, row.crm))
        row.key_id = self._keyring.primary
        row.access_expires_at = (
            datetime.fromisoformat(secrets["expires_at"]) if "expires_at" in secrets else None
        )

    def _open(self, row: CrmConnection) -> dict[str, str]:
        if row.status != "active" or row.secret is None:
            raise ConnectionDisabled(f"connection {row.id} is {row.status}")
        data: dict[str, str] = json.loads(self._keyring.decrypt(row.secret, _aad(row.id, row.crm)))
        return data

    async def create(
        self,
        owner: str,
        crm: CrmKind,
        endpoint: str,
        secrets: dict[str, str],
        *,
        label: str = "",
        account: str = "",
        meta: dict[str, Any] | None = None,
    ) -> ConnectionInfo:
        """A new active connection. The same CRM account connected again by the same owner replaces
        the earlier connection (its secret is erased)."""
        clean = await validate(crm, endpoint, secrets)
        row = CrmConnection(
            id=uuid.uuid4(),
            owner=owner,
            crm=crm.value,
            label=label,
            endpoint=clean,
            account=account,
            meta=meta or {},
            status="active",
        )
        row.token_version = 0
        self._seal(row, secrets)
        async with self._sessions.begin() as session:
            if account:
                earlier = await session.execute(
                    select(CrmConnection)
                    .where(
                        CrmConnection.owner == owner,
                        CrmConnection.crm == crm.value,
                        CrmConnection.account == account,
                        CrmConnection.status != "disabled",
                    )
                    .with_for_update()
                )
                for old in earlier.scalars():
                    self._erase(old, "replaced")
            session.add(row)
        return ConnectionInfo.of(row)

    async def put(
        self,
        owner: str,
        crm: CrmKind,
        endpoint: str,
        secrets: dict[str, str],
        *,
        label: str = "",
        account: str,
        meta: dict[str, Any] | None = None,
    ) -> ConnectionInfo:
        """The owner's live connection to this CRM account with new secrets, under the same id (so what the
        solutions keep per connection stays with it); a new one when there is none."""
        clean = await validate(crm, endpoint, secrets)
        async with self._sessions.begin() as session:
            found = await session.execute(
                select(CrmConnection)
                .where(
                    CrmConnection.owner == owner,
                    CrmConnection.crm == crm.value,
                    CrmConnection.account == account,
                    CrmConnection.status != "disabled",
                )
                .order_by(CrmConnection.created_at.desc())
                .limit(1)
                .with_for_update()
            )
            row = found.scalar_one_or_none()
            if row is not None:
                row.endpoint, row.label, row.meta, row.status = clean, label, meta or {}, "active"
                row.last_error = None
                self._seal(row, secrets)
                row.token_version += 1
                return ConnectionInfo.of(row)
        return await self.create(owner, crm, endpoint, secrets, label=label, account=account, meta=meta)

    @staticmethod
    def _erase(row: CrmConnection, reason: str | None) -> None:
        row.status = "disabled"
        row.secret = None
        row.key_id = None
        row.access_expires_at = None
        row.token_version += 1
        row.disabled_at = datetime.now(UTC)
        row.last_error = reason

    async def _row(
        self, session: AsyncSession, conn_id: uuid.UUID, owner: str | None, *, lock: bool = False
    ) -> CrmConnection:
        query = select(CrmConnection).where(CrmConnection.id == conn_id)
        if owner is not None:
            query = query.where(CrmConnection.owner == owner)
        if lock:
            query = query.with_for_update()
        row = (await session.execute(query)).scalar_one_or_none()
        if row is None:
            raise ConnectionNotFound(str(conn_id))
        return row

    async def get(self, conn_id: uuid.UUID, owner: str) -> ConnectionInfo:
        async with self._sessions() as session:
            return ConnectionInfo.of(await self._row(session, conn_id, owner))

    async def list(self, owner: str) -> list[ConnectionInfo]:
        async with self._sessions() as session:
            rows = await session.execute(
                select(CrmConnection).where(CrmConnection.owner == owner).order_by(CrmConnection.created_at)
            )
            return [ConnectionInfo.of(r) for r in rows.scalars()]

    async def secrets(self, conn_id: uuid.UUID) -> dict[str, str]:
        async with self._sessions() as session:
            return self._open(await self._row(session, conn_id, None))

    async def disable(self, conn_id: uuid.UUID, owner: str) -> dict[str, str] | None:
        """For good: the secret is erased, a new connection is needed to come back. Returns the
        secrets it held (to revoke them at the CRM), or None when there were none left."""
        async with self._sessions.begin() as session:
            row = await self._row(session, conn_id, owner, lock=True)
            held: dict[str, str] | None = None
            if row.secret is not None:
                held = json.loads(self._keyring.decrypt(row.secret, _aad(row.id, row.crm)))
            self._erase(row, None)
            return held

    async def disable_account(self, crm: CrmKind, account: str, reason: str) -> int:
        """Every live connection to this CRM account, whoever owns it: the CRM said the integration
        was removed there. Returns how many were disabled."""
        if not account:
            return 0
        async with self._sessions.begin() as session:
            rows = await session.execute(
                select(CrmConnection)
                .where(
                    CrmConnection.crm == crm.value,
                    CrmConnection.account == account,
                    CrmConnection.status != "disabled",
                )
                .with_for_update()
            )
            done = 0
            for row in rows.scalars():
                self._erase(row, reason)
                done += 1
            return done

    async def mark(self, conn_id: uuid.UUID, *, status: str | None = None, error: str | None = None) -> None:
        """Result of a check: when it ran, what failed (a short code, never a CRM message)."""
        async with self._sessions.begin() as session:
            row = await self._row(session, conn_id, None, lock=True)
            if row.status == "disabled":
                return
            if status is not None:
                row.status = status
            row.last_error = error
            row.checked_at = datetime.now(UTC)

    async def touch(self, owner: str) -> None:
        """The session opened a page: its connections are seen (written at most once an hour)."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(CrmConnection)
                .where(
                    CrmConnection.owner == owner,
                    CrmConnection.status != "disabled",
                    CrmConnection.seen_at < func.now() - timedelta(hours=1),
                )
                .values(seen_at=func.now())
            )

    async def expire_unseen(self, days: int) -> Sequence[tuple[CrmKind, dict[str, str]]]:
        """Erase the keys of connections their session has not opened for ``days`` (its cookie is gone
        by then, so nobody could disconnect them), and of ones waiting for a reconnect as long. Returns
        the secrets they held, to revoke them at the CRM."""
        age = timedelta(days=days)
        held: list[tuple[CrmKind, dict[str, str]]] = []
        async with self._sessions.begin() as session:
            rows = await session.execute(
                select(CrmConnection)
                .where(
                    CrmConnection.status != "disabled",
                    or_(
                        CrmConnection.seen_at < func.now() - age,
                        and_(
                            CrmConnection.status == "reauth_required",
                            CrmConnection.updated_at < func.now() - age,
                        ),
                    ),
                )
                .with_for_update()
            )
            for row in rows.scalars():
                if row.secret is not None:
                    held.append(
                        (
                            CrmKind(row.crm),
                            json.loads(self._keyring.decrypt(row.secret, _aad(row.id, row.crm))),
                        )
                    )
                self._erase(row, "expired")
        return held

    async def list_active(self, limit: int = 500) -> Sequence[ConnectionInfo]:
        async with self._sessions() as session:
            rows = await session.execute(
                select(CrmConnection)
                .where(CrmConnection.status == "active")
                .order_by(CrmConnection.checked_at.asc().nulls_first())
                .limit(limit)
            )
            return [ConnectionInfo.of(r) for r in rows.scalars()]

    # --- OAuth windows ---

    async def create_state(self, owner: str, crm: CrmKind, lang: str) -> str:
        state = _secrets.token_urlsafe(32)
        async with self._sessions.begin() as session:
            session.add(
                OAuthState(
                    id_hash=state_hash(state),
                    owner=owner,
                    crm=crm.value,
                    lang=lang,
                    expires_at=datetime.now(UTC) + STATE_TTL,
                )
            )
        return state

    async def attach_client(self, state: str, client_id: str, client_secret: str) -> bool:
        """Keys of the integration amoCRM created for this window; the first delivery wins and the
        state stays usable for the browser that comes back with the code."""
        key = state_hash(state)
        async with self._sessions.begin() as session:
            row = await session.get(OAuthState, key, with_for_update=True)
            if (
                row is None
                or row.crm != CrmKind.AMOCRM.value
                or row.used_at is not None
                or row.client is not None
                or row.expires_at <= datetime.now(UTC)
            ):
                return False
            blob = json.dumps({"client_id": client_id, "client_secret": client_secret}).encode()
            row.client = self._keyring.encrypt(blob, f"oauth-state:{key}".encode())
            return True

    async def consume_state(self, state: str, owner: str, crm: CrmKind) -> tuple[str, dict[str, str] | None]:
        """The window's language and the keys amoCRM sent for it. Once only, own session only."""
        key = state_hash(state)
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(OAuthState)
                .where(
                    OAuthState.id_hash == key,
                    OAuthState.owner == owner,
                    OAuthState.crm == crm.value,
                    OAuthState.used_at.is_(None),
                    OAuthState.expires_at > func.now(),
                )
                .values(used_at=func.now())
                .returning(OAuthState.lang, OAuthState.client)
            )
            found = result.first()
        if found is None:
            raise StateInvalid("oauth state")
        lang, blob = found
        client = None
        if blob is not None:
            client = json.loads(self._keyring.decrypt(blob, f"oauth-state:{key}".encode()))
        return lang, client

    async def purge_states(self) -> int:
        async with self._sessions.begin() as session:
            result = await session.execute(
                delete(OAuthState).where(OAuthState.expires_at < func.now() - STATE_TTL)
            )
            return int(getattr(result, "rowcount", 0) or 0)

    # --- the Bitrix24 application: portals where it is installed ---

    async def record_install(
        self,
        member_id: str,
        portal: str,
        app_token: str,
        refs: Iterable[ConnectionRef] = (),
        *,
        fresh: bool,
        sent: datetime | None = None,
    ) -> int:
        """The portal installed the application or updated it: its application token is kept as a hash. An
        update gives a new token, an installation after a removal may give the same one, so the token does
        not tell them apart; ``fresh`` does: the portal had no subscription of ours, and only a removal
        takes them away.

        ``fresh``: an installation from scratch, ``sent`` (the portal's own clock) is its time, which a
        removal is compared with (see ``uninstall``). What is older was made by an installation whose removal
        never reached us, and goes now; a connection opened since stays. Otherwise it is an update or the same
        event again: only the token changes. Returns how many connections went."""
        digest = hashlib.sha256(app_token.encode()).hexdigest()
        now = datetime.now(UTC)
        # never in the future: the portal's next removal would look late, and its data would stay
        at = min(sent or now, now)
        async with self._sessions.begin() as session:
            row = await session.get(Bitrix24Install, member_id, with_for_update=True)
            if row is None:
                row = Bitrix24Install(
                    member_id=member_id, portal=portal, app_token_hash=digest, installed_at=at
                )
                session.add(row)
                fresh = True  # nothing stands: whatever is there was left by an earlier installation
            row.portal, row.app_token_hash = portal, digest
            if not fresh:
                return 0
            row.installed_at = max(row.installed_at, at)
            return await self._purge_portal(session, member_id, refs, at)

    async def installed(self, member_id: str) -> str | None:
        """The portal host of an installation, or None."""
        async with self._sessions() as session:
            row = await session.get(Bitrix24Install, member_id)
            return None if row is None else row.portal

    async def uninstall(
        self,
        member_id: str,
        app_token: str,
        refs: Iterable[ConnectionRef] = (),
        *,
        sent: datetime | None = None,
    ) -> Removal | None:
        """The portal removed the application: when ``app_token`` is the one it installed with, all that is
        kept for the portal goes (the Market's terms: all data once the product is no longer used) and the
        installation is forgotten. None for a token that does not match.

        The event comes minutes after the removal, and the token is the same after the portal installs again.
        So a removal ``sent`` before the installation that stands now (both times are the portal's own) is
        about an earlier one, whose data went when this one was recorded: nothing changes. Anything not proven
        late (no time, the same second) erases everything."""
        digest = hashlib.sha256(app_token.encode()).hexdigest()
        async with self._sessions.begin() as session:
            row = await session.get(Bitrix24Install, member_id, with_for_update=True)
            if row is None or not hmac.compare_digest(row.app_token_hash, digest):
                return None
            if sent is not None and sent < row.installed_at:
                return Removal(0, late=True)
            await session.delete(row)
            return Removal(await self._purge_portal(session, member_id, refs))

    @classmethod
    async def _purge_portal(
        cls,
        session: AsyncSession,
        member_id: str,
        refs: Iterable[ConnectionRef],
        before: datetime | None = None,
    ) -> int:
        """Delete the connections the application made on a portal, whoever owns them, with all that is kept
        for them. ``before``: only what was there at that time, so a connection opened since stays (the same
        browser goes on with it after the portal installs again) and loses its older rows."""
        found = await session.execute(
            select(CrmConnection)
            .where(CrmConnection.crm == CrmKind.BITRIX24.value, CrmConnection.account == member_id)
            .with_for_update()
        )
        gone: list[uuid.UUID] = []
        stay: list[uuid.UUID] = []
        for row in found.scalars():
            (stay if before is not None and _opened(row) > before else gone).append(row.id)
        refs = tuple(refs)
        if gone:
            await cls._purge_rows(session, gone, refs)
            await session.execute(delete(CrmConnection).where(CrmConnection.id.in_(gone)))
        if stay:
            await cls._purge_rows(session, stay, refs, before)
        return len(gone)

    @staticmethod
    async def _purge_rows(
        session: AsyncSession,
        conns: Iterable[uuid.UUID],
        refs: Iterable[ConnectionRef],
        before: datetime | None = None,
    ) -> None:
        """Delete every row that names one of these connections in a ``connection_id`` column, and the rows of
        ``refs``; ``before``: only rows made (``created_at``) or, where that is not kept, last changed
        (``updated_at``) by that time. A table that keeps neither loses them all."""
        ids = [str(i) for i in conns]
        columns = await session.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns"
                " WHERE table_schema = current_schema() AND table_name <> 'crm_connections'"
                " AND column_name IN ('connection_id', 'created_at', 'updated_at') ORDER BY 1, 2"
            )
        )
        named: list[str] = []
        dated: dict[str, str] = {}
        for table, column in columns.all():
            if column == "connection_id":
                named.append(table)
            else:
                dated.setdefault(table, column)  # created_at sorts first
        targets = [(table, "connection_id::text", ids) for table in named]
        targets += [(r.table, _quoted(r.column), [r.template.format(id=i) for i in ids]) for r in refs]
        # names read from the schema or checked plain identifiers from code, quoted; the values are bound
        for table, column, values in targets:
            sql = f"DELETE FROM {_quoted(table)} WHERE {column} = ANY(:values)"  # noqa: S608  # nosec B608
            bound: dict[str, Any] = {"values": values}
            if before is not None and table in dated:
                sql += f" AND {_quoted(dated[table])} <= :before"
                bound["before"] = before
            await session.execute(text(sql), bound)

    # --- journal of CRM writes and the daily quota ---

    async def start_write(
        self, conn_id: uuid.UUID, owner: str, action: str, quota: int, *, scope: str | None = None
    ) -> uuid.UUID:
        """Reserve one write of the daily quota (the connection row is locked while counting, so two
        parallel checks cannot both take the last one). ``scope``: only writes whose action starts with it
        count, so solutions sharing a demo connection each keep a reserve of their own."""
        async with self._sessions.begin() as session:
            row = await self._row(session, conn_id, owner, lock=True)
            if row.status != "active":
                raise ConnectionDisabled(f"connection {row.id} is {row.status}")
            since = datetime.now(UTC) - timedelta(days=1)
            counted = select(func.count()).select_from(CrmWrite)
            counted = counted.where(CrmWrite.connection_id == conn_id, CrmWrite.created_at > since)
            if scope:
                counted = counted.where(CrmWrite.action.startswith(scope, autoescape=True))
            used = await session.scalar(counted)
            if (used or 0) >= quota:
                raise QuotaExceeded(f"{quota} writes per day")
            write = CrmWrite(id=uuid.uuid4(), connection_id=conn_id, owner=owner, crm=row.crm, action=action)
            session.add(write)
            return write.id

    async def finish_write(
        self,
        write_id: uuid.UUID,
        *,
        ok: bool,
        record_id: str | None = None,
        record_url: str | None = None,
        error: str | None = None,
    ) -> None:
        async with self._sessions.begin() as session:
            write = await session.get(CrmWrite, write_id, with_for_update=True)
            if write is not None:
                write.ok, write.record_id, write.record_url, write.error = ok, record_id, record_url, error

    async def writes(self, conn_id: uuid.UUID, owner: str, limit: int = 10) -> Sequence[WriteInfo]:
        async with self._sessions() as session:
            rows = await session.execute(
                select(CrmWrite)
                .where(CrmWrite.connection_id == conn_id, CrmWrite.owner == owner)
                .order_by(CrmWrite.created_at.desc())
                .limit(limit)
            )
            return [
                WriteInfo(w.id, w.action, w.record_id, w.record_url, w.ok, w.error, w.created_at)
                for w in rows.scalars()
            ]

    async def refresh_tokens(self, conn_id: uuid.UUID, stale_access: str, refresher: Refresher) -> TokenSet:
        """New tokens after ``stale_access`` was refused or expired; at most one refresh at a time.

        Refresh tokens of amoCRM are single-use: two workers refreshing at once would leave the
        connection with a dead token. One process waits on a lock, other processes on the row
        lock; whoever comes second finds tokens newer than the ones it saw and reuses them."""
        lock = self._locks.pop(conn_id, None) or asyncio.Lock()
        self._locks[conn_id] = lock
        while len(self._locks) > LOCKS_KEPT:
            oldest, held = next(iter(self._locks.items()))
            if held.locked():
                break
            del self._locks[oldest]
        async with lock:
            async with self._sessions.begin() as session:
                row = await self._row(session, conn_id, None, lock=True)
                secrets = self._open(row)
                current = tokens_of(secrets)
                if current.access_token != stale_access and not current.expiring():
                    return current
                try:
                    fresh = await refresher(current)
                except CrmAuthError as exc:
                    refused = exc
                else:
                    secrets.update(
                        access_token=fresh.access_token,
                        refresh_token=fresh.refresh_token,
                        expires_at=fresh.expires_at.isoformat(),
                    )
                    self._seal(row, secrets)
                    row.token_version += 1
                    return fresh
            # the CRM refused the refresh token: the user has to authorise again
            async with self._sessions.begin() as session:
                row = await self._row(session, conn_id, None, lock=True)
                row.status = "reauth_required"
            raise refused

    async def rotate_keys(self, sealed: Iterable[SealedColumn] = ()) -> "Rotation":
        """Re-encrypt everything that is not under the primary key: the CRM secrets, the OAuth windows and
        the ``sealed`` columns of the solutions. A value that does not open is named and skipped, the rest go
        on; then every bytea column of the schema is counted for values still under another key, so a column
        nobody declared (or a solution that did not load) shows up instead of passing for done."""
        result = Rotation()
        await self._rotate_secrets(result)
        for column in (OAUTH_CLIENTS, *sealed):
            await self._rotate_column(column, result)
        result.left = await self.left_under_other_keys()
        return result

    async def _rotate_column(self, col: SealedColumn, result: "Rotation") -> None:
        # the names are checked plain identifiers from code, never from a request
        pick = text(
            f"SELECT {col.key}, {col.column} FROM {col.table} WHERE {_other_key(col.column)} FOR UPDATE"  # noqa: S608  # nosec B608
        )
        put = text(f"UPDATE {col.table} SET {col.column} = :value WHERE {col.key} = :key")  # noqa: S608  # nosec B608
        async with self._sessions.begin() as session:
            rows = (await session.execute(pick, {"kid": self._keyring.primary.encode()})).all()
            for key, blob in rows:
                try:
                    fresh = self._keyring.reencrypt(bytes(blob), col.aad.format(id=key).encode())
                except SecretError:
                    result.broken.append(f"{col.table}:{key}")  # where, never the value
                    continue
                if fresh is not None:
                    await session.execute(put, {"value": fresh, "key": key})
                    result.done += 1

    async def _rotate_secrets(self, result: "Rotation") -> None:
        async with self._sessions.begin() as session:
            rows = await session.execute(
                select(CrmConnection)
                .where(CrmConnection.secret.is_not(None), CrmConnection.key_id != self._keyring.primary)
                .with_for_update()
            )
            for row in rows.scalars():
                try:
                    data: dict[str, Any] = json.loads(
                        self._keyring.decrypt(row.secret or b"", _aad(row.id, row.crm))
                    )
                except SecretError:
                    result.broken.append(f"crm_connections:{row.id}")
                    continue
                self._seal(row, data)
                result.done += 1

    async def left_under_other_keys(self) -> dict[str, int]:
        """``table.column`` -> values under another key than the primary, in every bytea column."""
        found: dict[str, int] = {}
        async with self._sessions.begin() as session:
            columns = await session.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns"
                    " WHERE table_schema = current_schema() AND data_type = 'bytea' ORDER BY 1, 2"
                )
            )
            for table, column in columns.all():
                count = text(f"SELECT count(*) FROM {_quoted(table)} WHERE {_other_key(_quoted(column))}")  # noqa: S608  # nosec B608
                n = (await session.execute(count, {"kid": self._keyring.primary.encode()})).scalar_one()
                if n:
                    found[f"{table}.{column}"] = int(n)
        return found

    def token_source(self, conn_id: uuid.UUID, refresher: Refresher | None) -> "StoredToken":
        return StoredToken(self, conn_id, refresher)


class StoredToken:
    """``TokenSource`` of an adapter backed by the store."""

    def __init__(self, store: ConnectionStore, conn_id: uuid.UUID, refresher: Refresher | None) -> None:
        self._store = store
        self._id = conn_id
        self._refresher = refresher

    def __repr__(self) -> str:
        return f"StoredToken({self._id})"

    async def token(self) -> str:
        tokens = tokens_of(await self._store.secrets(self._id))
        if tokens.expiring() and self._refresher is not None:
            return (
                await self._store.refresh_tokens(self._id, tokens.access_token, self._refresher)
            ).access_token
        return tokens.access_token

    async def refresh(self, stale: str) -> str:
        if self._refresher is None:
            raise CrmAuthError("token refused and cannot be refreshed", crm="platform", status=401)
        return (await self._store.refresh_tokens(self._id, stale, self._refresher)).access_token
