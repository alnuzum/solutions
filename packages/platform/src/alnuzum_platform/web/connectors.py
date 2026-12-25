"""What it takes to connect each CRM from the browser, and how to reach a stored connection.

- amoCRM: external integration. The window carries only our metadata; amoCRM creates an integration
  in the customer's account and posts its keys to ``/hooks/amocrm/secrets`` before the browser
  returns. Stored: tokens and the keys of that integration.
- Kommo: OAuth with our integration (one per environment). Stored: tokens.
- Zoho CRM: OAuth with our server-based client, the code is exchanged at the data centre named in the
  redirect. Stored: tokens and the accounts server.
- Bitrix24: an inbound webhook pasted by the user. Stored: the webhook address. Or our Market application:
  the portal opens its page with the tokens of the user who opened it; they are refreshed at the token
  server with our client secret, which proves the portal and the user. Stored: those tokens and the portal's
  ``member_id``.
- Odoo: address, database, login and API key. Stored: database, login, key.

Every address that came from the browser (amoCRM ``referer``, Zoho ``accounts-server``, the Bitrix24
webhook, the Odoo address) is checked against the CRM's own domains or for a public https address, and so is
the portal's address from the token server (the owner of a self-hosted Bitrix24 decides what it says),
before anything secret is sent to it.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import httpx

from alnuzum_crm.amocrm import AmoCRM, Kommo
from alnuzum_crm.base import CRM
from alnuzum_crm.bitrix24 import (
    Bitrix24,
    RestRequest,
    application_gone,
    check_portal,
    is_cloud,
    lacked,
    parse_webhook,
)
from alnuzum_crm.errors import (
    CrmAuthError,
    CrmError,
    CrmPermissionError,
    CrmRateLimited,
    CrmUnavailable,
    CrmValidationError,
)
from alnuzum_crm.http import ANSWER_TOO_LARGE, BAD_CERTIFICATE, RetryPolicy
from alnuzum_crm.netguard import BlockedAddress, check_public_url
from alnuzum_crm.oauth import (
    ZOHO_ACCOUNTS_HOSTS,
    ZOHO_DEVELOPER_API,
    ZOHO_US_API,
    Bitrix24Grant,
    PortalMoved,
    amo_exchange_code,
    amo_refresh,
    bitrix24_refresh,
    normalize_amo_domain,
    zoho_authorize_url,
    zoho_exchange_code,
    zoho_host,
    zoho_refresh,
)
from alnuzum_crm.odoo import Odoo
from alnuzum_crm.tokens import StaticToken, TokenSet, TokenSource
from alnuzum_crm.types import AccountInfo, CrmKind
from alnuzum_crm.zoho import ZohoCRM
from alnuzum_platform.config import Settings
from alnuzum_platform.store import Refresher

if TYPE_CHECKING:
    from alnuzum_platform.store import ConnectionInfo, ConnectionStore

OAUTH_CRMS = (CrmKind.AMOCRM, CrmKind.KOMMO, CrmKind.ZOHO)
FORM_CRMS = (CrmKind.BITRIX24, CrmKind.ODOO)
ZOHO_SCOPES = "ZohoCRM.modules.ALL,ZohoCRM.settings.ALL,ZohoCRM.org.READ,ZohoCRM.users.READ"
AMO_NAME = "Al-Nuzum"
AMO_DESCRIPTION = "Открытые решения Al-Nuzum: запись сделок, контактов и задач из ваших документов"
QUICK = RetryPolicy(max_retries=1, backoff=0.5)
#: the token server's word for a refresh token that works no more
DEAD_KEY = "invalid_grant"
#: the rights our Bitrix24 application asks for: deals, contacts, companies, to-dos and the timeline (crm),
#: products with stock (catalog), names of the users who lead deals (user_brief)
BITRIX24_SCOPES = ("crm", "catalog", "user_brief")
BITRIX24_EVENTS = "/hooks/bitrix24/events"


class DeadKey(Exception):
    """The token server takes this key of a self-hosted portal no more. A key also dies alone, unused for long
    or spent, so this says nothing of the portal: another key may still live."""


class LinkError(Exception):
    """A connection could not be made; ``code`` names the message for the user (``i18n`` key)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def portal_trouble(portal: str, exc: CrmError) -> str:
    """The message (``i18n`` key) about a portal that could not be asked. A self-hosted one has an owner who
    can do something about it. A name without an address and one that leads inside a network read the same."""
    miss = lacked(exc.code)
    if miss is not None:  # it answered: a module to update, not a server to open
        return f"lacks_{miss.module}"
    busy = isinstance(exc, CrmRateLimited) or (exc.status or 0) >= 500 or exc.code == ANSWER_TOO_LARGE
    if is_cloud(portal) or busy:
        return "e_unreachable"
    return "e_b24_cert" if exc.code == BAD_CERTIFICATE else "e_b24_closed"


@dataclass(frozen=True)
class Linked:
    crm: CrmKind
    endpoint: str
    account: str
    label: str
    secrets: dict[str, str]
    meta: dict[str, str]


def _expires(tokens: TokenSet) -> str:
    return tokens.expires_at.astimezone(UTC).isoformat()


class Connectors:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """``transport`` replaces the network in tests; in service it stays None, and Odoo then goes
        through the SSRF guard."""
        self.settings = settings
        self._transport = transport
        #: the journal of requests to the REST of Bitrix24 portals, set when the service starts
        self.on_bitrix24: Callable[[RestRequest], None] | None = None

    # --- OAuth ---

    def redirect_uri(self, crm: CrmKind) -> str:
        return f"{self.settings.origin}/oauth/{crm.value}/callback"

    def configured(self, crm: CrmKind) -> bool:
        s = self.settings
        if crm is CrmKind.KOMMO:
            return bool(s.kommo_client_id and s.kommo_client_secret.get_secret_value())
        if crm is CrmKind.ZOHO:
            return bool(s.zoho_client_id and s.zoho_client_secret.get_secret_value())
        return crm in (CrmKind.AMOCRM, CrmKind.BITRIX24, CrmKind.ODOO)

    def authorize_url(self, crm: CrmKind, state: str) -> str:
        if crm is CrmKind.AMOCRM:
            # the address amoCRM's own button.min.js builds: slash before "?", scopes[] with literal brackets
            query = urlencode(
                {
                    "state": state,
                    "mode": "popup",
                    "origin": self.settings.origin,
                    "name": AMO_NAME,
                    "description": AMO_DESCRIPTION,
                    "redirect_uri": self.redirect_uri(crm),
                    "secrets_uri": f"{self.settings.origin}/hooks/amocrm/secrets",
                    "logo": f"{self.settings.origin}/static/amocrm-logo.png",
                },
                quote_via=quote,
            )
            return f"https://www.amocrm.ru/oauth/?{query}&scopes[]=crm&scopes[]=notifications"
        if crm is CrmKind.KOMMO:
            query = urlencode({"client_id": self.settings.kommo_client_id, "state": state, "mode": "popup"})
            return f"https://www.kommo.com/oauth?{query}"
        if crm is CrmKind.ZOHO:
            return zoho_authorize_url(
                self.settings.zoho_client_id, self.redirect_uri(crm), state, ZOHO_SCOPES
            )
        raise ValueError(f"{crm.value} does not connect through OAuth")

    async def finish(
        self, crm: CrmKind, params: Mapping[str, str], client: Mapping[str, str] | None
    ) -> Linked:
        """Exchange the code from the redirect and find out which account it reaches."""
        code = params.get("code", "")
        if not code:
            raise LinkError("e_oauth")
        try:
            if crm is CrmKind.ZOHO:
                return await self._finish_zoho(code, params)
            return await self._finish_amo(crm, code, params, client)
        except (CrmError, ValueError):
            raise LinkError("e_oauth") from None

    async def _finish_amo(
        self, crm: CrmKind, code: str, params: Mapping[str, str], client: Mapping[str, str] | None
    ) -> Linked:
        domain = normalize_amo_domain(params.get("referer", ""), crm)
        if crm is CrmKind.AMOCRM:
            # the keys came to /hooks/amocrm/secrets for this very window, and the redirect names them
            if not client or params.get("client_id") != client.get("client_id"):
                raise LinkError("e_oauth")
            client_id, client_secret = client["client_id"], client["client_secret"]
        else:
            client_id = self.settings.kommo_client_id
            client_secret = self.settings.kommo_client_secret.get_secret_value()
        tokens = await amo_exchange_code(
            crm, domain, client_id, client_secret, self.redirect_uri(crm), code, transport=self._transport
        )
        cls = Kommo if crm is CrmKind.KOMMO else AmoCRM
        async with cls(
            domain, StaticToken(tokens.access_token, crm=crm.value), transport=self._transport, retry=QUICK
        ) as adapter:
            account = await adapter.account()
        secrets = {
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "expires_at": _expires(tokens),
        }
        if crm is CrmKind.AMOCRM:
            secrets |= {"client_id": client_id, "client_secret": client_secret}
        return Linked(crm, domain, account.id, account.name or domain, secrets, {"web": account.web})

    async def _finish_zoho(self, code: str, params: Mapping[str, str]) -> Linked:
        server = zoho_host(params.get("accounts-server") or "accounts.zoho.com", ZOHO_ACCOUNTS_HOSTS)
        tokens, api = await zoho_exchange_code(
            server,
            self.settings.zoho_client_id,
            self.settings.zoho_client_secret.get_secret_value(),
            self.redirect_uri(CrmKind.ZOHO),
            code,
            transport=self._transport,
        )
        try:
            account = await self._zoho_account(api, tokens.access_token)
        except CrmAuthError:
            if api != ZOHO_US_API:
                raise
            # a Developer Edition token: the token server names the US host, which refuses it
            api = ZOHO_DEVELOPER_API
            account = await self._zoho_account(api, tokens.access_token)
        secrets = {
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "expires_at": _expires(tokens),
            "accounts_server": server,
        }
        return Linked(CrmKind.ZOHO, api, account.id, account.name or api, secrets, {"web": account.web})

    async def _zoho_account(self, api: str, access_token: str) -> AccountInfo:
        async with ZohoCRM(
            api, StaticToken(access_token, crm="zoho"), transport=self._transport, retry=QUICK
        ) as adapter:
            return await adapter.account()

    # --- the Bitrix24 application ---

    def bitrix24_app_on(self) -> bool:
        s = self.settings
        return bool(s.bitrix24_client_id and s.bitrix24_client_secret.get_secret_value())

    def bitrix24_takes(self, portal: str) -> bool:
        """Whether the application works on this portal; a self-hosted one always connects by a webhook."""
        return is_cloud(portal) or self.settings.bitrix24_app_self_hosted

    async def bitrix24_grant(self, refresh_token: str) -> Bitrix24Grant:
        """New tokens for a refresh token a portal sent, and whose they are (CrmAuthError when it is not a
        token of our application)."""
        return await bitrix24_refresh(
            self.settings.bitrix24_client_id,
            self.settings.bitrix24_client_secret.get_secret_value(),
            refresh_token,
            transport=self._transport,
        )

    async def bitrix24_admin(self, grant: Bitrix24Grant) -> bool:
        """Whether the user of these tokens administers the portal (``user.admin``, answered by the portal
        the token server named). Asked with patience: it is the first request with a new token, and the event
        of an installation comes once."""
        async with self._bitrix24_of(grant) as adapter:
            return (await adapter.call("user.admin")).get("result") is True

    async def bitrix24_subscribed(self, grant: Bitrix24Grant) -> bool:
        """Whether the portal has a subscription of the application to its removal (an administrator sees all
        of them). A portal keeps the subscriptions through updates and drops them only with the application,
        so False means an installation from scratch. Asked before subscribing: a repeated ``event.bind``
        answers "already" about its own first try too. The handler's address does not matter: after a move
        of this site the portals have the old one."""
        async with self._bitrix24_of(grant) as adapter:
            found = (await adapter.call("event.get")).get("result")
        if not isinstance(found, list):
            raise CrmUnavailable("no list of subscriptions in the answer", crm=CrmKind.BITRIX24.value)
        return any(isinstance(h, dict) and str(h.get("event", "")).upper() == "ONAPPUNINSTALL" for h in found)

    async def bitrix24_bind_uninstall(self, grant: Bitrix24Grant) -> None:
        """Ask the portal to tell us when the application is removed there (the installer's token, once).
        A portal over its request limit is waited for: an installation without the event does not count."""
        await self._bitrix24_bind(grant, "ONAPPUNINSTALL")

    async def bitrix24_bind_update(self, grant: Bitrix24Grant) -> None:
        """Ask the portal to tell us when the application is updated there: its application token changes."""
        await self._bitrix24_bind(grant, "ONAPPUPDATE")

    async def bitrix24_bind_install(self, grant: Bitrix24Grant) -> None:
        """At the Market's installation step: ask the portal to post ``ONAPPINSTALL`` when the step finishes.
        A portal binds it by itself only for an application without that step."""
        await self._bitrix24_bind(grant, "ONAPPINSTALL")

    def _bitrix24(self, webhook_url: str | None = None, **kw: Any) -> Bitrix24:
        """The one place an adapter of Bitrix24 is made: every request it sends goes to the journal."""
        return Bitrix24(webhook_url, transport=self._transport, on_request=self.on_bitrix24, **kw)

    def _bitrix24_of(self, grant: Bitrix24Grant, retry: RetryPolicy | None = None) -> Bitrix24:
        return self._bitrix24(
            portal=grant.portal,
            tokens=StaticToken(grant.tokens.access_token, crm="bitrix24"),
            retry=retry or RetryPolicy(max_retries=3, backoff=1.0),
        )

    async def _bitrix24_bind(self, grant: Bitrix24Grant, event: str) -> None:
        async with self._bitrix24_of(grant) as adapter:
            try:
                await adapter.call(
                    "event.bind", {"event": event, "handler": f"{self.settings.origin}{BITRIX24_EVENTS}"}
                )
            except CrmValidationError as exc:
                # ERROR_CORE "Handler already binded": the portal keeps the first binding
                if "already" not in str(exc).lower():
                    raise

    async def bitrix24_installed(
        self, info: "ConnectionInfo", secrets: Mapping[str, str], store: "ConnectionStore", portal: str
    ) -> bool | None:
        """Whether our application is installed on the portal of this connection, in the words of the portal
        at its present address (``portal``); None: they say neither. ``app.info`` answers every user of an
        installed application. When the key does not work and cannot be refreshed, the portal is asked with
        the old one: it tells a key of a removed application from a dead one (see ``application_gone``),
        and so may the token server. CrmUnavailable and CrmRateLimited are raised: there is no point in
        asking with another key.

        In the cloud the vendor answers for every name. The name of a self-hosted portal may lapse and be
        bought by anybody, so there the token server is asked first: it names the present address, and the
        question goes there. A refresh token may be single-use, so every exchange keeps the new one in the
        store: a key we have used up ourselves must not look like a dead one. Of a dead one, and of no other
        refusal, DeadKey is raised: whether to believe the address is for whoever has asked with every key
        (``bitrix24_answers``)."""
        old = StaticToken(secrets["access_token"], crm=CrmKind.BITRIX24.value)
        member = secrets["member_id"]
        answer = None
        try:
            if is_cloud(portal):
                active = info.status == "active" and info.endpoint == portal
                answer = await self._bitrix24_ask(
                    portal, self._bitrix24_tokens(info, secrets, store) if active else old
                )
                if answer is None and active:
                    answer = await self._bitrix24_ask(portal, old)
                if answer is not None or active:
                    return answer
            try:
                fresh = await store.refresh_tokens(info.id, None, self._bitrix24_refresher(member, portal))
            except (CrmUnavailable, CrmRateLimited, PortalMoved):
                raise
            except CrmError as exc:
                if application_gone(exc):
                    return False
                if exc.code != DEAD_KEY or is_cloud(portal):
                    return None  # too many requests, a page of maintenance, our own keys refused
                raise DeadKey from None
        except PortalMoved as moved:
            if moved.portal is None:
                return None  # the key lives, the portal is where we cannot ask
            portal, fresh = moved.portal, moved.tokens
        return await self._bitrix24_ask(portal, StaticToken(fresh.access_token, crm=CrmKind.BITRIX24.value))

    async def bitrix24_answers(self, portal: str, secrets: Mapping[str, str]) -> bool | None:
        """The same in the words of whoever answers at this address, asked with the key as it is."""
        return await self._bitrix24_ask(
            portal, StaticToken(secrets["access_token"], crm=CrmKind.BITRIX24.value)
        )

    async def _bitrix24_ask(self, portal: str, tokens: TokenSource) -> bool | None:
        try:
            async with self._bitrix24(portal=portal, tokens=tokens, retry=QUICK, timeout=10.0) as adapter:
                await adapter.call("app.info")
        except (CrmUnavailable, CrmRateLimited, PortalMoved):
            raise
        except CrmError as exc:
            if application_gone(exc):
                return False
            # the application is there, this employee may not use it
            return True if exc.code == "user_access_error" else None
        return True

    # --- forms ---

    async def link_bitrix24(self, webhook_url: str) -> Linked:
        url = webhook_url.strip()
        try:
            host, _ = parse_webhook(url)
        except ValueError:
            raise LinkError("e_webhook") from None
        try:
            await check_portal(host)
        except BlockedAddress:
            raise LinkError("e_b24_closed") from None
        try:
            async with self._bitrix24(url, retry=QUICK) as adapter:
                account = await adapter.account()
        except (CrmAuthError, CrmPermissionError, CrmValidationError):
            raise LinkError("e_webhook_refused") from None
        except CrmError as exc:
            raise LinkError(portal_trouble(host, exc)) from None
        return Linked(CrmKind.BITRIX24, host, account.id, host, {"webhook_url": url}, {"web": account.web})

    async def link_odoo(self, url: str, database: str, login: str, api_key: str) -> Linked:
        try:
            clean = (await check_public_url(url.strip())) if self._transport is None else url.strip()
            async with Odoo(
                clean,
                database.strip(),
                login.strip(),
                api_key.strip(),
                transport=self._transport,
                retry=QUICK,
            ) as adapter:
                account = await adapter.account()
        except CrmAuthError:
            raise LinkError("e_odoo_refused") from None
        except CrmError:
            raise LinkError("e_unreachable") from None
        except (ValueError, OSError):
            # not https, a private address, or a name that does not resolve
            raise LinkError("e_odoo_url") from None
        secrets = {"database": database.strip(), "login": login.strip(), "api_key": api_key.strip()}
        return Linked(
            CrmKind.ODOO,
            clean,
            account.id,
            f"{database.strip()} · {login.strip()}",
            secrets,
            {"web": account.web},
        )

    # --- stored connections ---

    def adapter(self, info: "ConnectionInfo", secrets: Mapping[str, str], store: "ConnectionStore") -> CRM:
        crm = info.crm
        if crm in (CrmKind.AMOCRM, CrmKind.KOMMO):
            tokens: TokenSource = StaticToken(secrets["access_token"], crm=crm.value)
            if secrets.get("refresh_token"):
                if crm is CrmKind.AMOCRM:
                    cid, csecret = secrets.get("client_id", ""), secrets.get("client_secret", "")
                else:
                    cid = self.settings.kommo_client_id
                    csecret = self.settings.kommo_client_secret.get_secret_value()
                redirect = self.redirect_uri(crm)

                async def amo_refresher(current: TokenSet) -> TokenSet:
                    return await amo_refresh(
                        crm, info.endpoint, cid, csecret, redirect, current, transport=self._transport
                    )

                tokens = store.token_source(info.id, amo_refresher)
            cls = Kommo if crm is CrmKind.KOMMO else AmoCRM
            return cls(info.endpoint, tokens, transport=self._transport)
        if crm is CrmKind.ZOHO:
            server = secrets["accounts_server"]

            async def zoho_refresher(current: TokenSet) -> TokenSet:
                return await zoho_refresh(
                    server,
                    self.settings.zoho_client_id,
                    self.settings.zoho_client_secret.get_secret_value(),
                    current,
                    transport=self._transport,
                )

            return ZohoCRM(
                info.endpoint, store.token_source(info.id, zoho_refresher), transport=self._transport
            )
        if crm is CrmKind.BITRIX24 and "webhook_url" in secrets:
            return self._bitrix24(secrets["webhook_url"])
        if crm is CrmKind.BITRIX24:
            return self._bitrix24(portal=info.endpoint, tokens=self._bitrix24_tokens(info, secrets, store))
        return Odoo(
            info.endpoint,
            secrets["database"],
            secrets["login"],
            secrets["api_key"],
            transport=self._transport,
        )

    def _bitrix24_tokens(
        self, info: "ConnectionInfo", secrets: Mapping[str, str], store: "ConnectionStore"
    ) -> TokenSource:
        return store.token_source(info.id, self._bitrix24_refresher(secrets["member_id"], info.endpoint))

    def _bitrix24_refresher(self, member: str, portal: str) -> Refresher:
        """An exchange at the token server for a portal thought to be at this address. Tokens of another
        portal (one registered anew) are kept as well: the key is not dead."""

        async def refresher(current: TokenSet) -> TokenSet:
            try:
                grant = await self.bitrix24_grant(current.refresh_token)
            except PortalMoved as moved:
                raise PortalMoved(moved.tokens, member, None) from None
            if grant.member_id != member:
                raise PortalMoved(grant.tokens, member, None)
            if grant.portal != portal:
                raise PortalMoved(grant.tokens, member, grant.portal)
            return grant.tokens

        return refresher

    @staticmethod
    def account_of(info: "ConnectionInfo") -> AccountInfo:
        return AccountInfo(info.account, info.label, str(info.meta.get("web", "")))

    async def revoke(self, crm: CrmKind, secrets: Mapping[str, str]) -> bool:
        """Give the token back where the CRM allows it (Zoho: a user has at most 20 refresh tokens)."""
        if crm is not CrmKind.ZOHO or not secrets.get("refresh_token"):
            return False
        try:
            server = zoho_host(secrets.get("accounts_server", ""), ZOHO_ACCOUNTS_HOSTS)
            async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as http:
                resp = await http.post(
                    f"https://{server}/oauth/v2/token/revoke", params={"token": secrets["refresh_token"]}
                )
        except (httpx.HTTPError, ValueError):
            return False
        return resp.status_code == 200


def check_deal_title(lang: str, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")
    if lang == "ru":
        return f"Al-Nuzum: проверка подключения · e2e · {stamp}"
    return f"Al-Nuzum: connection check · e2e · {stamp}"
