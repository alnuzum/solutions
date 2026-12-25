"""OAuth 2.0 of amoCRM, Kommo, Zoho CRM and our Bitrix24 application: consent URL, code exchange, refresh.

Every host that receives a secret is checked against the CRM's own domains first: the account
domain and the accounts server come from the browser redirect, which the user controls.
"""

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from alnuzum_crm.bitrix24 import endpoint_host, is_cloud, portal_account
from alnuzum_crm.errors import CrmAuthError, CrmError, CrmUnavailable
from alnuzum_crm.tokens import TokenSet
from alnuzum_crm.types import CrmKind

AMO_SUFFIXES = (".amocrm.ru", ".amocrm.com")
KOMMO_SUFFIXES = (".kommo.com",)
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

ZOHO_ACCOUNTS_HOSTS = frozenset(
    {
        "accounts.zoho.com",
        "accounts.zoho.eu",
        "accounts.zoho.in",
        "accounts.zoho.com.au",
        "accounts.zoho.jp",
        "accounts.zoho.com.cn",
        "accounts.zoho.sa",
        "accounts.zoho.uk",
        "accounts.zohocloud.ca",
    }
)
ZOHO_API_HOSTS = frozenset(
    {
        "www.zohoapis.com",
        "www.zohoapis.eu",
        "www.zohoapis.in",
        "www.zohoapis.com.au",
        "www.zohoapis.jp",
        "www.zohoapis.com.cn",
        "www.zohoapis.sa",
        "www.zohoapis.uk",
        "www.zohoapis.ca",
        # the Developer Edition (US): a token issued for it answers only here
        "developer.zohoapis.com",
    }
)


# a Developer Edition token is answered only on its own host, yet the token server names the US one: when
# that refuses the token, a connection tries this host once (no other host, no pattern)
ZOHO_US_API, ZOHO_DEVELOPER_API = "www.zohoapis.com", "developer.zohoapis.com"


# API host of a Zoho data centre → host of its web interface (deal links)
ZOHO_WEB_HOSTS = {
    "www.zohoapis.com": "crm.zoho.com",
    "www.zohoapis.eu": "crm.zoho.eu",
    "www.zohoapis.in": "crm.zoho.in",
    "www.zohoapis.com.au": "crm.zoho.com.au",
    "www.zohoapis.jp": "crm.zoho.jp",
    "www.zohoapis.com.cn": "crm.zoho.com.cn",
    "www.zohoapis.sa": "crm.zoho.sa",
    "www.zohoapis.uk": "crm.zoho.uk",
    "www.zohoapis.ca": "crm.zohocloud.ca",
    "developer.zohoapis.com": "developer.zoho.com",
}


def normalize_amo_domain(raw: str, kind: CrmKind = CrmKind.AMOCRM) -> str:
    """ "sub", "sub.amocrm.ru", "https://sub.amocrm.ru/leads" → "sub.amocrm.ru"; anything outside
    the CRM's domains is refused, since the domain is where the server sends the token."""
    suffixes = KOMMO_SUFFIXES if kind is CrmKind.KOMMO else AMO_SUFFIXES
    value = raw.strip().lower()
    if "://" in value:
        value = urlsplit(value).hostname or ""
    value = value.split("/")[0].rstrip(".")
    if value and "." not in value:
        value += suffixes[0]
    for suffix in suffixes:
        if value.endswith(suffix) and _LABEL.match(value[: -len(suffix)]):
            return value
    raise ValueError(f"not a {kind.value} account domain")


def zoho_host(raw: str, allowed: frozenset[str]) -> str:
    """ "https://accounts.zoho.eu" or "accounts.zoho.eu" → "accounts.zoho.eu", only from the list."""
    value = raw.strip().lower()
    parts = urlsplit(value if "://" in value else f"https://{value}")
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme != "https" or parts.port not in (None, 443) or host not in allowed:
        raise ValueError("not a Zoho data-centre host")
    return host


def amo_authorize_url(kind: CrmKind, client_id: str, state: str) -> str:
    host = "www.kommo.com" if kind is CrmKind.KOMMO else "www.amocrm.ru"
    return f"https://{host}/oauth?" + urlencode(
        {"client_id": client_id, "state": state, "mode": "post_message"}
    )


def zoho_authorize_url(client_id: str, redirect_uri: str, state: str, scopes: str) -> str:
    query = {
        "client_id": client_id,
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
    }
    return "https://accounts.zoho.com/oauth/v2/auth?" + urlencode(query)


def _error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.reason_phrase or "error"
    if isinstance(data, dict):
        for key in ("hint", "detail", "error_description", "error", "title"):
            if data.get(key):
                return str(data[key])[:300]
    return resp.reason_phrase or "error"


async def _post(
    crm: str, url: str, *, transport: httpx.AsyncBaseTransport | None, **kw: Any
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20.0, transport=transport, follow_redirects=False) as http:
        try:
            resp = await http.post(url, **kw)
        except httpx.TransportError as exc:
            raise CrmUnavailable(f"token endpoint unreachable ({type(exc).__name__})", crm=crm) from None
    if resp.status_code in (400, 401, 403):
        raise CrmAuthError(f"authorisation refused: {_error(resp)}", crm=crm, status=resp.status_code)
    if resp.status_code != 200:
        raise CrmError(f"token endpoint answered {resp.status_code}", crm=crm, status=resp.status_code)
    data = resp.json()
    if not isinstance(data, dict) or "access_token" not in data:
        # Zoho answers 200 with {"error": "invalid_code"} for a used or expired code
        raise CrmAuthError(f"authorisation refused: {_error(resp)}", crm=crm, status=resp.status_code)
    return data


def _expires(data: dict[str, Any], default: int) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=int(data.get("expires_in", default)))


async def amo_exchange_code(
    kind: CrmKind,
    domain: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TokenSet:
    domain = normalize_amo_domain(domain, kind)
    body = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    }
    data = await _post(kind.value, f"https://{domain}/oauth2/access_token", transport=transport, json=body)
    return TokenSet(data["access_token"], data["refresh_token"], _expires(data, 86400))


async def amo_refresh(
    kind: CrmKind,
    domain: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    tokens: TokenSet,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TokenSet:
    """amoCRM refresh tokens are single-use: the answer carries the next one, store it."""
    domain = normalize_amo_domain(domain, kind)
    body = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
        "refresh_token": tokens.refresh_token,
        "redirect_uri": redirect_uri,
    }
    data = await _post(kind.value, f"https://{domain}/oauth2/access_token", transport=transport, json=body)
    return TokenSet(data["access_token"], data["refresh_token"], _expires(data, 86400))


async def zoho_exchange_code(
    accounts_server: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[TokenSet, str]:
    """Tokens and the API domain of the user's data centre."""
    host = zoho_host(accounts_server, ZOHO_ACCOUNTS_HOSTS)
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "code": code,
    }
    data = await _post("zoho", f"https://{host}/oauth/v2/token", transport=transport, data=form)
    api = zoho_host(str(data.get("api_domain", "")), ZOHO_API_HOSTS)
    return TokenSet(data["access_token"], data["refresh_token"], _expires(data, 3600)), api


async def zoho_refresh(
    accounts_server: str,
    client_id: str,
    client_secret: str,
    tokens: TokenSet,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TokenSet:
    """Zoho keeps the refresh token; only the access token (one hour) is new. Zoho allows ten
    new access tokens per ten minutes, so callers keep the token until it expires."""
    host = zoho_host(accounts_server, ZOHO_ACCOUNTS_HOSTS)
    form = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": tokens.refresh_token,
    }
    data = await _post("zoho", f"https://{host}/oauth/v2/token", transport=transport, data=form)
    return TokenSet(data["access_token"], tokens.refresh_token, _expires(data, 3600))


#: the token server of Bitrix24 applications: a fixed host, so no address from a request decides where our
#: client secret goes (``oauth.bitrix.info`` answers the same, 29.11.2026)
BITRIX24_OAUTH = "https://oauth.bitrix24.tech/oauth/token/"


@dataclass(frozen=True)
class Bitrix24Grant:
    """What the token server says about a refresh token of our application: new tokens, and on which
    portal (``member_id``, the host of ``client_endpoint``) and for which user they work.

    ``portal`` is None for a self-hosted portal: its address there is the ``Host`` of the last request to it,
    which anybody may send (seen live), so these tokens have no address to go to until ``at`` gives them
    one."""

    tokens: TokenSet
    member_id: str
    portal: str | None
    user_id: str
    scope: str

    def at(self, opened: str) -> "Bitrix24Grant":
        """The same for the address the user of these tokens opened the application at, the only one they may
        be sent to. In the cloud it must be the one the token server names, CrmAuthError for any other.
        Outside the cloud what the server names is not looked at, a cloud name neither: anybody could shut the
        portal out by it. Whoever shows tokens of a cloud portal there holds them, and has a portal of their
        own."""
        given = self.portal is not None and not is_cloud(self.portal)
        if not given and not is_cloud(opened):
            return replace(self, portal=opened)
        if self.portal != opened:
            raise CrmAuthError("the application is open at another address than its portal's", crm="bitrix24")
        return self

    @property
    def account(self) -> str:
        """What this portal is kept under (``portal_account``)."""
        if self.portal is None:
            raise ValueError("a self-hosted portal is not known without its address")
        return portal_account(self.member_id, self.portal)

    def __repr__(self) -> str:
        return f"Bitrix24Grant(portal={self.portal!r}, member_id={self.member_id!r}, user={self.user_id!r})"


class PortalMoved(CrmAuthError):
    """An exchange that went through, for tokens of a cloud portal that is at another address by now
    (``portal``), or of another portal than was thought (None: there is nowhere to send them). The token sent
    may be spent, so ``tokens`` may be the only key left: keep them, and send them to no other address."""

    def __init__(self, tokens: TokenSet, member_id: str, portal: str | None) -> None:
        text = "the portal is at another address" if portal else "the token is of another portal"
        super().__init__(text, crm="bitrix24", status=401)
        self.tokens, self.member_id, self.portal = tokens, member_id, portal


async def bitrix24_refresh(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Bitrix24Grant:
    """Exchange a refresh token at the token server. Only a token issued to our ``client_id`` passes with our
    secret, so the answer also proves where a request of a portal came from. Each answer carries the next
    refresh token: store it."""
    if not (client_id and client_secret and refresh_token):
        raise CrmAuthError("authorisation refused: no token", crm="bitrix24", status=400)
    params = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
    }
    async with httpx.AsyncClient(timeout=20.0, transport=transport, follow_redirects=False) as http:
        try:
            resp = await http.get(BITRIX24_OAUTH, params=params)
        except httpx.TransportError as exc:
            raise CrmUnavailable(
                f"token endpoint unreachable ({type(exc).__name__})", crm="bitrix24"
            ) from None
    if resp.status_code >= 500:
        status = resp.status_code
        raise CrmUnavailable(f"token endpoint answered {status}", crm="bitrix24", status=status)
    try:
        data = resp.json()
    except ValueError:
        data = None
    # seen live (2026-12), 400 each time: "invalid_grant" for a refresh token that works no more,
    # "wrong_client" and "invalid_client" for our own id and secret, whatever the token
    if not isinstance(data, dict) or not data.get("access_token") or not data.get("refresh_token"):
        code = str(data.get("error", ""))[:40] if isinstance(data, dict) else ""
        raise CrmAuthError(
            f"authorisation refused: {_error(resp)}",
            crm="bitrix24",
            status=resp.status_code,
            code=code or None,
        )
    member = str(data.get("member_id", ""))
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", member):
        raise CrmAuthError("the token server named no portal id", crm="bitrix24")
    tokens = TokenSet(str(data["access_token"]), str(data["refresh_token"]), _expires(data, 3600))
    try:
        named = endpoint_host(str(data.get("client_endpoint", "")))
    except ValueError:
        named = ""
    portal = named if is_cloud(named) else None
    return Bitrix24Grant(tokens, member, portal, str(data.get("user_id", "")), str(data.get("scope", "")))
