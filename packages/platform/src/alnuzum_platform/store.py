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
the Zoho hosts against the CRM's own domains, the Odoo address and a self-hosted Bitrix24 portal (of a
webhook or of the application) for https, a public name and public IPs. The addresses of Odoo and of every
Bitrix24 are looked at again on every connect, see ``netguard``.

A connection of the Bitrix24 application has what its portal is kept under as its ``account``: the
``member_id`` of a cloud portal, the ``member_id`` and the address together of a self-hosted one
(``portal_account`` of the adapter); below, ``member_id`` of an installation is that. The application's
removal from the portal erases exactly those, and leaves webhook connections of the same portal (``account``
is their host) alone. Its ``meta["opened"]`` (epoch seconds) is the last time the portal opened the
application page for it: one opened since a removal belongs to the installation after it, and stays.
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

from sqlalchemy import and_, delete, func, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alnuzum_crm.bitrix24 import BOX, check_portal, parse_webhook, portal_host
from alnuzum_crm.errors import CrmAuthError
from alnuzum_crm.netguard import check_public_url
from alnuzum_crm.oauth import (
    ZOHO_ACCOUNTS_HOSTS,
    ZOHO_API_HOSTS,
    PortalMoved,
    normalize_amo_domain,
    zoho_host,
)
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
#: in ``meta`` of a connection: since when the token server says that its portal has no application (epoch)
TOLD = "told"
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
class Installation:
    """A portal where the Bitrix24 application is installed; ``member_id``: what it is kept under. ``at``:
    when the portal sent the last event of an installation or an update we took, by its own clock."""

    member_id: str
    portal: str
    app_token_hash: str
    at: datetime
    removed_at: datetime | None = None  # a removal nobody could confirm yet

    def signed(self, app_token: str) -> bool:
        return hmac.compare_digest(self.app_token_hash, _token_hash(app_token))


def _event_time(sent: datetime | None) -> datetime:
    """Never in the future: the portal's next removal would look late, and its data would stay."""
    now = datetime.now(UTC)
    return min(sent or now, now)


def _token_hash(app_token: str) -> str:
    return hashlib.sha256(app_token.encode()).hexdigest()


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
    if crm is CrmKind.BITRIX24:
        host = portal_host(endpoint) if app else parse_webhook(secrets["webhook_url"])[0]
        await check_portal(host)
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
        # exchanges of tokens under way and their connections: each is done to its end (``refresh_tokens``)
        self._exchanges: dict[asyncio.Task[TokenSet], uuid.UUID] = {}

    def _seal(self, row: CrmConnection, secrets: dict[str, str]) -> None:
        row.secret = self._keyring.encrypt(json.dumps(secrets).encode(), _aad(row.id, row.crm))
        row.key_id = self._keyring.primary
        row.access_expires_at = (
            datetime.fromisoformat(secrets["expires_at"]) if "expires_at" in secrets else None
        )

    def _open(self, row: CrmConnection, *, waiting: bool = False) -> dict[str, str]:
        """The keys of a working connection (``waiting``: of one that waits for a reconnect too)."""
        works = row.status == "active" or (waiting and row.status == "reauth_required")
        if not works or row.secret is None:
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

    async def list_active(self, limit: int = 500, *, boxes: bool = True) -> Sequence[ConnectionInfo]:
        """``boxes``: whether with the connections our application made on self-hosted Bitrix24 portals."""
        async with self._sessions() as session:
            rows = await session.execute(
                select(CrmConnection)
                .where(CrmConnection.status == "active")
                .where(true() if boxes else CrmConnection.account.not_like(f"{BOX}%"))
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

    async def forget_earlier(
        self, member_id: str, refs: Iterable[ConnectionRef], sent: datetime | None = None
    ) -> int:
        """The portal had no subscription of ours when it sent an installation event: updates keep them and
        only a removal takes them away, so the installation we know of was removed and nobody told us. It is
        forgotten and what is older than the event (``sent``) goes; a connection opened since stays.

        Committed before the portal is asked to subscribe us again, so it does not depend on what comes next:
        once the subscription is there, no later event can tell such a portal from an updated one. An
        installation recorded at the time of this very event or later stands. Returns how many connections
        went."""
        at = _event_time(sent)
        async with self._sessions.begin() as session:
            row = await session.get(Bitrix24Install, member_id, with_for_update=True)
            if row is None or row.installed_at >= at:
                return 0  # without an installation record_install does the same
            await session.delete(row)
            return await self._purge_portal(session, member_id, refs, at)

    async def record_install(
        self,
        member_id: str,
        portal: str,
        app_token: str,
        refs: Iterable[ConnectionRef] = (),
        *,
        sent: datetime | None = None,
    ) -> int | None:
        """The portal installed the application or updated it: its application token is kept as a hash, with
        the time of the event by the portal's own clock (``sent``). An update brings a new token and deletes
        nothing (see ``forget_earlier`` for an installation from scratch); with no installation standing,
        whatever is older was left by an earlier one, and goes.

        Returns how many connections went; None and no change for an event older than the last one taken, or
        for another token without a time: an old token brought back would refuse the portal's removal."""
        digest = _token_hash(app_token)
        at = _event_time(sent)
        async with self._sessions.begin() as session:
            # two events of a first installation at once: the second waits for the row of the first
            await session.execute(
                insert(Bitrix24Install)
                .values(member_id=member_id, portal=portal, app_token_hash="", installed_at=at)  # nosec B106
                .on_conflict_do_nothing()
            )
            row = await session.get_one(Bitrix24Install, member_id, with_for_update=True)
            new = not row.app_token_hash
            if not new and (
                at < row.installed_at
                or (sent is None and not hmac.compare_digest(row.app_token_hash, digest))
            ):
                return None
            await self._moved(session, row, portal)
            row.app_token_hash, row.installed_at = digest, at
            if row.removed_at is not None:
                row.removed_at = None
                await self._untold(session, member_id)
            return await self._purge_portal(session, member_id, refs, at) if new else 0

    @staticmethod
    async def _moved(session: AsyncSession, row: Bitrix24Install, portal: str) -> None:
        """The portal is at this address now. Connections of its earlier address wait for a reconnect: a name
        the portal has left may be somebody else's, and no live token goes there."""
        if row.portal == portal:
            return
        row.portal = portal
        await session.execute(
            update(CrmConnection)
            .where(
                CrmConnection.crm == CrmKind.BITRIX24.value,
                CrmConnection.account == row.member_id,
                CrmConnection.endpoint != portal,
                CrmConnection.status == "active",
            )
            .values(status="reauth_required", last_error="auth")
        )

    async def portal_moved(self, member_id: str, portal: str) -> None:
        """The token server named another address of an installed cloud portal: it is its ``member_id``, which
        stays when the address changes, so the installation goes on at the new one. A self-hosted portal does
        not move: at another address it is another one."""
        async with self._sessions.begin() as session:
            row = await session.get(Bitrix24Install, member_id, with_for_update=True)
            if row is not None:
                await self._moved(session, row, portal)

    async def installation(self, member_id: str) -> Installation | None:
        async with self._sessions() as session:
            row = await session.get(Bitrix24Install, member_id)
            if row is None:
                return None
            return Installation(
                row.member_id, row.portal, row.app_token_hash, row.installed_at, row.removed_at
            )

    async def installation_signed(self, app_token: str) -> Installation | None:
        """The one installation with this application token; None when there are several: the owner of a
        self-hosted portal chooses the token it installs with."""
        async with self._sessions() as session:
            found = await session.execute(
                select(Bitrix24Install.member_id)
                .where(Bitrix24Install.app_token_hash == _token_hash(app_token))
                .limit(2)
            )
            members = list(found.scalars())
        standing = await self.installation(members[0]) if len(members) == 1 else None
        return standing if standing is not None and standing.signed(app_token) else None

    async def installed(self, member_id: str) -> str | None:
        """The portal host of an installation, or None."""
        found = await self.installation(member_id)
        return None if found is None else found.portal

    async def portal_keys(
        self, member_id: str, limit: int
    ) -> Sequence[tuple[ConnectionInfo, dict[str, str] | None]]:
        """The connections the application made on a portal that still hold keys, to ask the portal with:
        working ones first, then the last opened. None instead of keys that do not open: they are there."""
        async with self._sessions() as session:
            found = await session.execute(
                select(CrmConnection).where(
                    CrmConnection.crm == CrmKind.BITRIX24.value,
                    CrmConnection.account == member_id,
                    CrmConnection.status != "disabled",
                    CrmConnection.secret.is_not(None),
                )
            )
            picked = sorted(found.scalars(), key=lambda r: (r.status == "active", _opened(r)), reverse=True)
            keys: list[tuple[ConnectionInfo, dict[str, str] | None]] = []
            for row in picked[:limit]:
                try:
                    secrets = json.loads(self._keyring.decrypt(row.secret or b"", _aad(row.id, row.crm)))
                except SecretError:
                    secrets = None
                keys.append((ConnectionInfo.of(row), secrets))
            return keys

    async def portals_in_doubt(self) -> Sequence[str]:
        """``member_id`` of portals the application may be gone from: a key of a connection there does not
        work any more, there are connections without an installation, or a removal waits for its proof."""
        async with self._sessions() as session:
            found = await session.execute(
                select(CrmConnection.account)
                .outerjoin(Bitrix24Install, Bitrix24Install.member_id == CrmConnection.account)
                .where(
                    CrmConnection.crm == CrmKind.BITRIX24.value,
                    CrmConnection.meta["via"].astext == "app",
                    or_(
                        Bitrix24Install.member_id.is_(None),
                        and_(CrmConnection.status == "reauth_required", CrmConnection.secret.is_not(None)),
                    ),
                )
                .union(select(Bitrix24Install.member_id).where(Bitrix24Install.removed_at.is_not(None)))
            )
            return list(found.scalars())

    async def forget_portal(
        self,
        member_id: str,
        refs: Iterable[ConnectionRef],
        standing: Installation | None,
        before: datetime,
        *,
        proven: bool = True,
    ) -> int | None:
        """The portal has no application any more: all that is kept for it goes (the Market's terms: all data
        once the product is no longer used) and the installation is forgotten. ``standing`` and ``before``:
        the installation the portal was asked about and when. If the portal has installed or updated the
        application since, or is at another address by now, None and nothing changes; a connection opened
        since stays for the installation whose event is still on its way.

        Not ``proven``: nobody could ask the portal. The connections go all the same, the installation stays
        and is marked: without it the application would not open in a portal that still has it."""
        async with self._sessions.begin() as session:
            row = await session.get(Bitrix24Install, member_id, with_for_update=True)
            if (None if row is None else (row.app_token_hash, row.installed_at, row.portal)) != (
                None if standing is None else (standing.app_token_hash, standing.at, standing.portal)
            ):
                return None
            if row is not None and proven:
                await session.delete(row)
            elif row is not None:
                row.removed_at = row.removed_at or before
            return await self._purge_portal(session, member_id, refs, before)

    async def removal_waits(self, standing: Installation, before: datetime) -> None:
        """A removal of this installation, asked about at ``before``, that its own address has not confirmed:
        everything stays and the installation is marked."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Bitrix24Install)
                .where(
                    Bitrix24Install.member_id == standing.member_id,
                    Bitrix24Install.installed_at == standing.at,
                    Bitrix24Install.app_token_hash == standing.app_token_hash,
                    Bitrix24Install.removed_at.is_(None),
                )
                .values(removed_at=before)
            )

    async def told_gone(self, standing: Installation, at: datetime) -> datetime:
        """The token server says, asked at ``at``, that the application is not installed, and the portal says
        nothing. Marks this installation like ``removal_waits`` (one made while it was asked is another) and
        returns since when the server says so. That time is its own (``meta["told"]`` of every connection that
        holds a key), whoever posted a removal before; a connection made or opened since has none, and the
        time starts anew."""
        async with self._sessions.begin() as session:
            install = await session.get(Bitrix24Install, standing.member_id, with_for_update=True)
            asked_about = (standing.at, standing.app_token_hash)
            if install is None or (install.installed_at, install.app_token_hash) != asked_about:
                return at
            install.removed_at = install.removed_at or at
            keys = await self._with_keys(session, standing.member_id)
            told = [(row.meta or {}).get(TOLD) for row in keys]
            since = min((t for t in told if isinstance(t, int)), default=None)
            if since is None or not all(isinstance(t, int) for t in told):
                since = int(at.timestamp())
                for row in keys:
                    row.meta = (row.meta or {}) | {TOLD: since}
            return datetime.fromtimestamp(since, UTC)

    @staticmethod
    async def _with_keys(session: AsyncSession, member_id: str) -> Sequence[CrmConnection]:
        found = await session.execute(
            select(CrmConnection)
            .where(
                CrmConnection.crm == CrmKind.BITRIX24.value,
                CrmConnection.account == member_id,
                CrmConnection.secret.is_not(None),
            )
            .with_for_update()
        )
        return found.scalars().all()

    @classmethod
    async def _untold(cls, session: AsyncSession, member_id: str) -> None:
        for row in await cls._with_keys(session, member_id):
            if TOLD in (row.meta or {}):
                row.meta = {k: v for k, v in row.meta.items() if k != TOLD}

    async def not_removed(self, member_id: str) -> None:
        """The portal says it has the application: a removal that waited for its proof was not one."""
        async with self._sessions.begin() as session:
            row = await session.get(Bitrix24Install, member_id, with_for_update=True)
            if row is not None:
                row.removed_at = None
                await self._untold(session, member_id)

    @classmethod
    async def _purge_portal(
        cls,
        session: AsyncSession,
        member_id: str,
        refs: Iterable[ConnectionRef],
        before: datetime,
    ) -> int:
        """Delete the connections the application made on a portal, whoever owns them, with all that is kept
        for them, as of ``before``: a connection opened since stays (the same browser goes on with it after
        the portal installs again) and loses its older rows."""
        found = await session.execute(
            select(CrmConnection)
            .where(CrmConnection.crm == CrmKind.BITRIX24.value, CrmConnection.account == member_id)
            .with_for_update()
        )
        gone: list[uuid.UUID] = []
        stay: list[uuid.UUID] = []
        for row in found.scalars():
            (stay if _opened(row) > before else gone).append(row.id)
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

    async def refresh_tokens(
        self, conn_id: uuid.UUID, stale_access: str | None, refresher: Refresher
    ) -> TokenSet:
        """New tokens after ``stale_access`` was refused or expired; at most one refresh at a time. With None
        the token server is asked whatever the kept tokens are, for a connection waiting for a reconnect too:
        for its word about the portal.

        Refresh tokens of amoCRM are single-use: two workers refreshing at once would leave the
        connection with a dead token. One process waits on a lock, other processes on the row
        lock; whoever comes second finds tokens newer than the ones it saw and reuses them.

        For the same reason an exchange once begun goes on to the write in a task of its own: a caller out of
        time or gone is let go, but by then the CRM may have spent the old token and the new one is only
        here. The lock is held until the exchange is over, whoever still waits for it."""
        lock = self._locks.pop(conn_id, None) or asyncio.Lock()
        self._locks[conn_id] = lock
        while len(self._locks) > LOCKS_KEPT:
            oldest, held = next(iter(self._locks.items()))
            if held.locked():
                break
            del self._locks[oldest]
        await lock.acquire()  # a caller cancelled up to here has begun nothing

        def over(task: asyncio.Task[TokenSet]) -> None:
            lock.release()
            self._exchanges.pop(task, None)
            if not task.cancelled():
                task.exception()  # taken here: there may be nobody left to raise it to

        task = asyncio.create_task(self._exchange(conn_id, stale_access, refresher))
        self._exchanges[task] = conn_id
        task.add_done_callback(over)
        return await asyncio.shield(task)

    async def _exchange(self, conn_id: uuid.UUID, stale_access: str | None, refresher: Refresher) -> TokenSet:
        moved: PortalMoved | None = None
        async with self._sessions.begin() as session:
            row = await self._row(session, conn_id, None, lock=True)
            secrets = self._open(row, waiting=stale_access is None)
            current = tokens_of(secrets)
            if stale_access not in (None, current.access_token) and not current.expiring():
                return current
            try:
                try:
                    fresh = await refresher(current)
                except PortalMoved as exc:  # no caller goes on at the old address, the new key is kept
                    moved, fresh = exc, exc.tokens
                    row.status, row.last_error = "reauth_required", "auth"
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
                if moved is None:
                    return fresh
        if moved is not None:
            if moved.portal is not None:  # after the row is let go: the move takes the locks in its own order
                await self.portal_moved(moved.member_id, moved.portal)
            raise moved
        # the CRM refused the refresh token: the user has to authorise again
        async with self._sessions.begin() as session:
            row = await self._row(session, conn_id, None, lock=True)
            row.status = "reauth_required"
        raise refused

    async def exchanges_over(self, seconds: float, conn_id: uuid.UUID | None = None) -> bool:
        """Wait for the exchange of a connection's tokens (of all connections) that is under way, if any, so
        long at most; whether none is left. Its caller may be gone, its database connection is not."""
        tasks = [task for task, key in self._exchanges.items() if conn_id in (None, key)]
        return not tasks or not (await asyncio.wait(tasks, timeout=seconds))[1]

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
