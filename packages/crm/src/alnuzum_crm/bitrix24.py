"""Bitrix24, in the cloud or self-hosted, through an inbound webhook or the OAuth tokens of our Market
application. A self-hosted portal is reached at its public name over https on port 443, like a cloud one.

What differs from other CRMs, checked live:
- the INN lives in a requisite (``crm.requisite``, preset "Organisation") of the company; in Kazakhstan the
  BIN of a company and the IIN of a sole proprietor have fields of their own (``TAX_FIELDS``; by the
  documentation, not checked live);
- duplicates are found by ``crm.duplicate.findbycomm`` (e-mail, phone) right after a write;
- deal lines are product rows with their own price and quantity; a row may have no product;
  the deal amount is not recounted from the rows, so it is set explicitly;
- a file goes to the deal timeline as a comment with the file attached;
- a task is a CRM to-do (``crm.activity.todo.add``): a webhook with the crm scope cannot create
  tasks of the Tasks module without the extra task scope;
- the portal takes two requests a second, ``BURST`` more after a pause, and answers 503
  ``QUERY_LIMIT_EXCEEDED`` over its limit.

The webhook URL is a secret (the token is in the path): it never appears in errors or logs. Through the
application the same methods go to ``https://<portal>/rest/<method>.json`` with the access token in the
body (never in the address), and a token the portal calls expired is refreshed once and the call repeated.

``on_request`` is told about every request to the portal's REST, a repeated one too (``RestRequest``): the
Market asks a server-side application to keep such a journal. It gets the names of methods and the outcome,
never a token, an address, a parameter or a value.
"""

import asyncio
import base64
import contextlib
import hashlib
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar, NamedTuple
from urllib.parse import urlencode, urlsplit

import httpx

from alnuzum_crm.base import (
    CRM,
    DESCRIPTION_LIMIT,
    TEXT_LIMIT,
    answers_checked,
    article,
    at_most_one,
    aware,
    bad_answer,
    catalog_lines,
    counted,
    cut,
    dec,
    digits,
    hits_in_order,
    host,
    in_period,
    lookup_keys,
    positive,
    record_id,
    ref,
    require_one,
    round_money,
    same_due,
    same_email,
    same_name,
    same_phone,
    same_text,
    search_text,
)
from alnuzum_crm.errors import (
    CrmAuthError,
    CrmError,
    CrmNotFound,
    CrmPermissionError,
    CrmRateLimited,
    CrmUnavailable,
    CrmUnsupported,
    CrmValidationError,
)
from alnuzum_crm.http import (
    ANSWER_TOO_LARGE,
    MAX_ANSWER,
    MAX_READING,
    HttpCore,
    RetryPolicy,
    lighter,
    shared_limiter,
)
from alnuzum_crm.netguard import BlockedAddress, guarded_transport, resolve_public
from alnuzum_crm.tokens import TokenSource
from alnuzum_crm.types import (
    AccountInfo,
    ClientTask,
    CompanyHit,
    CompanyIn,
    ContactIn,
    CreatedDeal,
    CrmKind,
    Deal,
    DealHit,
    DealIn,
    DealLine,
    DealStatus,
    DealUpdate,
    FileIn,
    Leftovers,
    Page,
    Product,
    ProductIn,
    Purchase,
    Stage,
    TaskIn,
    User,
)

#: the zones of cloud portals; a name anywhere else is a self-hosted one
CLOUD_SUFFIXES = (
    ".bitrix24.ru",
    ".bitrix24.by",
    ".bitrix24.kz",
    ".bitrix24.com",
    ".bitrix24.de",
    ".bitrix24.eu",
    ".bitrix24.es",
    ".bitrix24.fr",
    ".bitrix24.it",
    ".bitrix24.pl",
    ".bitrix24.uk",
    ".bitrix24.in",
    ".bitrix24.id",
    ".bitrix24.vn",
    ".bitrix24.jp",
    ".bitrix24.cn",
    ".bitrix24.co",
    ".bitrix24.com.br",
    ".bitrix24.com.tr",
    ".bitrix24.uz",
)
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
#: the last label is a word: no way of writing an IP address (``127.1``, ``0x7f.1``) ends so
_ZONE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,58}[a-z0-9]")
#: zones that never lead to a public server: reserved ones (RFC 2606, 6761, 6762, 7686, 8375) and the
#: usual names of a company's own network
INTERNAL_ZONES = frozenset(
    {"localhost", "local", "internal", "intranet", "private", "corp", "home", "lan", "localdomain", "domain",
     "workgroup", "arpa", "test", "example", "invalid", "onion", "alt"}
)  # fmt: skip
#: the longest name taken: it is a connection's label too
HOST_LIMIT = 200
_PATH = re.compile(r"/rest/(\d{1,10})/([A-Za-z0-9]{8,64})/?")
AUTH_CODES = frozenset(
    {"INVALID_CREDENTIALS", "NO_AUTH_FOUND", "invalid_token", "expired_token", "WRONG_AUTH_TYPE"}
)
SCOPE_CODES = frozenset(
    {"insufficient_scope", "ACCESS_DENIED", "PAYMENT_REQUIRED", "ERROR_REST_ACCESS_DENIED"}
)


@dataclass(frozen=True)
class RestRequest:
    """One request to the REST of a portal, as a journal may keep it."""

    at: datetime
    portal: str
    method: str
    #: None: no answer came
    status: int | None
    #: the portal's error code, ``no_json`` for an answer that is not one, ``empty`` for an error
    #: without a code, the class of a network error
    error: str | None
    ms: int
    #: the methods inside a ``batch`` and how many times each
    nested: dict[str, int] = field(default_factory=dict)


# a machine code of an error (``ERROR_CORE``, ``expired_token``, ``100``). A portal decides what it writes
# there, so nothing else is taken for a code: a phone or a tax number is longer than five digits
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,59}|[0-9]{1,5}")


#: the code of an error about a method the portal does not have: this and the name we called it by, never a
#: word of the portal. A self-hosted portal gets a method with an update of the module it belongs to
#: (settings/cloud-and-on-premise/on-premise/versions.md)
LACKS = "lacks:"
_LACKS = re.compile(LACKS + r"([a-z0-9_.]{1,60})")


class Lacked(NamedTuple):
    method: str
    #: crm, catalog or rest (the platform itself)
    module: str


def lacked(code: str | None) -> Lacked | None:
    """The method a portal does not have and its module, by the code of an error; None for another code."""
    found = _LACKS.fullmatch(code or "")
    if found is None:
        return None
    module = found[1].partition(".")[0]
    return Lacked(found[1], module if module in ("crm", "catalog") else "rest")


def _cloud_zone(host: str) -> str | None:
    return next((z for z in CLOUD_SUFFIXES if host.endswith(z) or host == z[1:]), None)


def is_cloud(host: str) -> bool:
    """Whether a name that passed ``portal_host`` is of a cloud portal: the vendor answers for it. Never a
    proof of which portal it is: that is its ``member_id``."""
    return _cloud_zone(host) is not None


def portal_host(raw: str) -> str:
    """The host of a portal, lower case, ASCII: a cloud one ("acme.bitrix24.kz") or the public name of a
    self-hosted one ("b24.acme.com", an IDN as punycode); ValueError for anything else. A portal name
    (``DOMAIN`` of a request, ``client_endpoint`` of the token server) passes here before the server sends
    anything to it, and what passes is safe in a header, a cookie or an address: letters, digits, dots and
    dashes."""
    host = raw.strip().lower().rstrip(".")
    if not host.isascii():
        if re.search(r"[\s/\\@?#:%\[\]]", host):  # a name alone, not a piece of an address
            raise ValueError("not a Bitrix24 portal")
        try:
            host = httpx.URL(f"https://{host}").raw_host.decode("ascii")
        except (httpx.InvalidURL, UnicodeError):
            raise ValueError("not a Bitrix24 portal") from None
    labels = host.split(".")
    # fullmatch: "$" of a pattern also matches before a final newline
    if len(host) > HOST_LIMIT or len(labels) < 2 or not all(_LABEL.fullmatch(x) for x in labels):
        raise ValueError("not a Bitrix24 portal")
    zone = _cloud_zone(host)
    if zone is not None:
        if len(labels) != zone.count(".") + 1:
            raise ValueError("not a Bitrix24 cloud portal")
    elif not _ZONE.fullmatch(labels[-1]) or labels[-1] in INTERNAL_ZONES:
        raise ValueError("not a public name of a Bitrix24 portal")
    return host


#: how what a self-hosted portal is kept under begins
BOX = "box:"


def portal_account(member_id: str, portal: str) -> str:
    """What a portal of the application is kept under. In the cloud it is the ``member_id``. A self-hosted one
    is its ``member_id`` together with the address the application was opened at: anybody may show us any
    address, and what one address says must decide about nothing kept for another. 64 characters; the colon is
    in no ``member_id``, and the host of a webhook has a dot."""
    if is_cloud(portal):
        return member_id
    return BOX + hashlib.sha256(f"{member_id}@{portal}".encode()).hexdigest()[:60]


async def check_portal(host: str) -> None:
    """When a portal is saved: a self-hosted name must lead to public addresses only (``BlockedAddress``).
    A cloud name is the vendor's; it is looked at on every connection like all the rest."""
    if not is_cloud(host):
        await resolve_public(host, 443)


def endpoint_host(url: str) -> str:
    """The portal of an https address on the default port (``client_endpoint`` of the token server); any
    other scheme or port is a ValueError, never read as if it were the right one."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.username or parts.password:
        raise ValueError("a Bitrix24 portal has an https address on port 443")
    return portal_host(parts.hostname or "")


def parse_webhook(url: str) -> tuple[str, str]:
    """ "https://portal.bitrix24.ru/rest/1/token/" → (host, base URL without the trailing slash).

    Only https on the default port, the public name of a portal and the inbound-webhook path pass."""
    host = endpoint_host(url)
    parts = urlsplit(url.strip())
    if parts.query or parts.fragment:
        raise ValueError("a Bitrix24 webhook has no query")
    m = _PATH.fullmatch(parts.path)
    if not m:
        raise ValueError("not an inbound webhook address (/rest/<user>/<token>/)")
    return host, f"https://{host}/rest/{m.group(1)}/{m.group(2)}"


def _json(resp: httpx.Response) -> Any:
    """The JSON of an answer, None for anything else (one nested too deep to read is not JSON either). Parsed
    once: the journal, the refresh of a token and the call itself all look into it."""
    if "json" not in resp.extensions:
        try:
            resp.extensions["json"] = resp.json()
        except (ValueError, RecursionError):
            resp.extensions["json"] = None
    return resp.extensions["json"]


def _said(value: Any) -> str:
    """A code or a text an answer carries, its beginning: a portal may put anything of any size there."""
    return value[:500] if isinstance(value, str) else str(value) if isinstance(value, int) else ""


def _limit_answer(resp: httpx.Response) -> bool:
    return resp.status_code in (429, 503) and b"QUERY_LIMIT_EXCEEDED" in resp.content


#: what a portal answers about an application token it no longer takes: refresh once and repeat
TOKEN_REFUSED = frozenset({"expired_token", "invalid_token", "NO_AUTH_FOUND"})


#: the portal sees a token for the first time and could not ask the token server about it: it gives up after
#: 15 seconds and has run nothing, so the request is sent again (rest/lib/oauth/auth.php, seen live)
UNCHECKED = "CONNECTION_ERROR"
#: a 401 that takes no right away: that one, and an application the portal holds back for its load
NOT_NOW = frozenset({UNCHECKED, "OVERLOAD_LIMIT"})


def _refused_as(resp: httpx.Response, codes: Iterable[str]) -> bool:
    if resp.status_code != 401:
        return False
    data = _json(resp)
    return isinstance(data, dict) and _said(data.get("error")) in codes


def application_gone(exc: CrmError) -> bool:
    """The answer says that our application is not installed on the portal: ``APPLICATION_NOT_FOUND`` of the
    portal (apidocs.bitrix24.ru/settings/app-uninstallation.html), ``ERROR_OAUTH`` "Application not installed"
    when the portal had to ask the token server (errors of bitrix24/b24pysdk), ``NOT_INSTALLED`` of the token
    server. A dead token (``invalid_grant``, ``expired_token``) does not say it, and neither does a refusal of
    our own keys (``wrong_client``, ``invalid_client``)."""
    return exc.code in ("APPLICATION_NOT_FOUND", "NOT_INSTALLED") or (
        exc.code == "ERROR_OAUTH" and "not installed" in exc.message.lower()
    )


def _machine_code(code: str, secrets: Iterable[str]) -> str:
    """The error code of a portal, or "other" for what is not one: it goes to the log and into an address, and
    a portal may answer with our own key there."""
    return code if _CODE.fullmatch(code) and not any(s in code for s in secrets) else "other"


def _error_code(resp: httpx.Response, secrets: Iterable[str]) -> str | None:
    """The error of an answer for the journal: the code alone, never ``error_description`` (it may quote a
    value). Of a ``batch`` that failed in part, the code of its first failed method."""
    data = _json(resp)
    if not isinstance(data, dict):
        return "no_json"
    found = data.get("error")
    result = data.get("result")
    if found is None and isinstance(result, dict) and isinstance(result.get("result_error"), dict):
        first = next(iter(result["result_error"].values()), None)
        found = first.get("error", "") if isinstance(first, dict) else first
    if found is None:
        return None if resp.status_code < 400 else "other"
    code = _said(found)
    if not code:
        return "empty" if found == "" else "other"
    return _machine_code(code, secrets)


def _nested(method: str, body: dict[str, Any]) -> dict[str, int]:
    cmds = body.get("cmd") if method == "batch" else None
    names = (str(c).partition("?")[0] for c in cmds.values()) if isinstance(cmds, dict) else ()
    return dict(Counter(n for n in names if re.fullmatch(r"[a-z0-9_.]+", n)))


def _makes(method: str, body: dict[str, Any]) -> bool:
    """Whether a request makes a record: a method of the REST does when its name ends with ``add``, a batch
    when one inside it does."""
    return any(name.endswith(".add") for name in (method, *_nested(method, body)))


def _dt(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(cut(value, 64)) if value else None
    except ValueError:
        return None


#: the fields of a row that hold the number of a record
ID_KEYS = frozenset(
    {"ID", "ENTITY_ID", "COMPANY_ID", "CONTACT_ID", "PRODUCT_ID", "SECTION_ID", "MEASURE", "id", "iblockId",
     "productIblockId"}
)  # fmt: skip
#: how many phones, mails or sites of one record are read
VALUES_LIMIT = 100


def _field(key: str, value: Any) -> Any:
    if key in ID_KEYS:
        return ref(value)
    if key == "XML_ID":
        return article(value)
    if isinstance(value, list):  # PHONE, EMAIL, WEB
        return [{"VALUE": cut(v.get("VALUE"))} for v in value[:VALUES_LIMIT] if isinstance(v, dict)]
    if isinstance(value, str):
        return cut(value, DESCRIPTION_LIMIT if key in ("DESCRIPTION", "COMMENT") else TEXT_LIMIT)
    return value if isinstance(value, int | float) else None


def _items(value: Any) -> list[dict[str, Any]]:
    """The rows of an answer, the one way they come in: every value a number of a record, a number or a short
    text. A row whose own id is none is left out."""
    if isinstance(value, dict):
        value = list(value.values())
    rows = (
        [{k: _field(k, v) for k, v in r.items()} for r in value or [] if isinstance(r, dict)]
        if isinstance(value, list)
        else []
    )
    return [r for r in rows if all(r[k] is not None for k in ("ID", "id") if k in r)]


def _semantic(value: Any) -> DealStatus:
    return DealStatus.WON if value == "S" else DealStatus.LOST if value == "F" else DealStatus.OPEN


DEAL_FIELDS = ["ID", "TITLE", "STAGE_ID", "STAGE_SEMANTIC_ID", "OPPORTUNITY", "COMPANY_ID", "CONTACT_ID"]


def php_query(params: dict[str, Any]) -> str:
    """The parameters of a REST method as a command of ``batch``: PHP's ``http_build_query``
    (``filter[WEB][0]=…&select[0]=ID``)."""
    pairs: list[tuple[str, str]] = []

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{prefix}[{k}]" if prefix else str(k), v)
        elif isinstance(value, list | tuple):
            for i, v in enumerate(value):
                walk(f"{prefix}[{i}]", v)
        elif isinstance(value, bool):
            pairs.append((prefix, "Y" if value else "N"))
        elif value is not None:
            pairs.append((prefix, str(value)))

    walk("", params)
    return urlencode(pairs)


def _rows(found: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The rows one command of a batch gave (an empty answer comes as ``[]`` or not at all)."""
    got = found.get(key)
    return _items(got) if isinstance(got, list) else []


#: where a requisite keeps a tax number: the INN, and the BIN and the IIN of Kazakhstan (requisites/universal/
#: crm-requisite-fields.md). Key of a batch -> field
TAX_FIELDS = {"inn": "RQ_INN", "bin": "RQ_BIN", "iin": "RQ_IIN"}
#: the length of RQ_BIN and RQ_IIN (crm/field-length-limits.md); a BIN and an IIN have exactly as many digits
KZ_DIGITS = 12
#: rows of one page of a list
PAGE = 50
#: requests a quiet portal gets at once. It counts them for each address they come from, takes two a second
#: off the count and refuses over 50 (250 and five a second on the Enterprise plan; limits.md). A fifth of
#: that: other processes of ours behind the same address have counts of their own here and one there
BURST = 10
#: pipelines whose stages are read, a request for each
MAX_PIPELINES = 100
#: a method inside a batch did not run now and may run later; any other error is a refusal
BUSY_CODES = frozenset(
    {"INTERNAL_SERVER_ERROR", "ERROR_UNEXPECTED_ANSWER", "OPERATION_TIME_LIMIT", "OVERLOAD_LIMIT"}
)


#: how many times a search inside a batch the portal was too busy for is asked again, and a request whose
#: token it could not check
BUSY_REPEATS = 2
#: lists asked for in one batch. It takes 50, but the portal reads them one after another and has a minute for
#: a request (limits.md), of which we wait for ``timeout``: on a large portal a search takes a second
LISTS = 25
#: a list to read: the method, its parameters, how many rows
Ask = tuple[str, dict[str, Any], int]


def _busy(exc: CrmError) -> bool:
    return isinstance(exc, CrmRateLimited | CrmUnavailable | CrmAuthError) or exc.code in BUSY_CODES


def _tax_search(number: str) -> dict[str, tuple[str, dict[str, Any]]]:
    """A search of every tax field, for a batch: the filter of ``crm.requisite.list`` has no "or". The field
    itself is read too: ``_tax_owners`` compares it."""
    return {
        key: (
            "crm.requisite.list",
            {"filter": {name: number, "ENTITY_TYPE_ID": 4}, "select": ["ENTITY_ID", name]},
        )
        for key, name in TAX_FIELDS.items()
    }


#: the searches a portal may refuse and the rest still counts
KZ_KEYS = frozenset(TAX_FIELDS) - {"inn"}


def _tax_owners(found: dict[str, Any], number: str) -> tuple[list[int], list[str], CrmError | None]:
    """What ``_tax_search`` gave: the companies, those found by RQ_INN first, and the fields this portal
    answers about; a field it refuses is left out, as if it were not there. Last, the error of a field the
    portal was too busy for: with nothing found nobody can say the company is not there.

    A row counts only when it holds the number: a portal that passes over a filter it does not know (as it
    does with %WEB, %EMAIL and %PHONE) gives its first companies, and the deal would go to a stranger. The
    right one may then be on a later page: not found by this field."""
    ids: list[int] = []
    known: list[str] = []
    late: CrmError | None = None
    for key, name in TAX_FIELDS.items():
        got = found.get(key)
        if isinstance(got, CrmError):
            late = got if _busy(got) else late
            continue
        known.append(name)
        ids += [
            int(r["ENTITY_ID"])
            for r in _rows(found, key)
            if r.get("ENTITY_ID") and digits(r.get(name)) == number
        ]
    return ids, known, late


def _numbers(value: Any) -> list[int]:
    return [int(i) for x in value if (i := ref(x))] if isinstance(value, list) else []


def _rows_of(result: Any) -> list[dict[str, Any]]:
    """The rows a list gave, by itself or under a name of its own (``{"products": [...]}``)."""
    if isinstance(result, dict):
        result = next((v for v in result.values() if isinstance(v, list)), [])
    return _items(result)


def _person(row: dict[str, Any]) -> str:
    return cut(" ".join(x for x in (cut(row.get("NAME")), cut(row.get("LAST_NAME"))) if x))


def _tax_numbers(row: dict[str, Any]) -> list[str]:
    return [n for name in TAX_FIELDS.values() if (n := digits(row.get(name)))]


#: what tells the rows of a deal apart: the product, how many, the price
RowKind = tuple[str, Decimal, Decimal]
#: what one line of a deal takes in memory without its name, rounded up
LINE_WEIGHT = 1000
NO_BBCODE = str.maketrans({"[": "［", "]": "］"})  # fullwidth brackets read the same, parse as text


@answers_checked
class Bitrix24(CRM):
    kind: ClassVar[CrmKind] = CrmKind.BITRIX24
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {"inn", "fractional_amount", "delete", "line_prices", "stock", "close_date"}
    )
    #: our units to the symbols of ``crm.measure.list``
    UNITS: ClassVar[dict[str, str]] = {"шт": "шт", "м": "м", "кг": "кг", "л": "л.", "г": "г"}

    def __init__(
        self,
        webhook_url: str | None = None,
        *,
        portal: str | None = None,
        tokens: TokenSource | None = None,
        rate: float = 2,
        retry: RetryPolicy | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        on_request: Callable[[RestRequest], None] | None = None,
    ) -> None:
        """Either an inbound ``webhook_url``, or a ``portal`` host and the ``tokens`` of our
        application installed there. ``on_request`` must return at once: the call waits for it."""
        self._on_request = on_request
        self._tokens: TokenSource | None = None
        # every key this adapter has sent: the portal knows them and may quote them in an error
        self._spent: set[str] = set()
        if webhook_url is not None and portal is None and tokens is None:
            self.host, self._base = parse_webhook(webhook_url)
            self._spent.add(self._base.rsplit("/", 1)[1])
        elif webhook_url is None and portal is not None and tokens is not None:
            self.host = portal_host(portal)
            self._base = f"https://{self.host}/rest"
            self._tokens = tokens
        else:
            raise ValueError("a Bitrix24 adapter takes a webhook address or a portal with tokens")
        # httpx logs every request URL at INFO, and this URL holds the token
        logging.getLogger("httpx").setLevel(
            max(logging.getLogger("httpx").getEffectiveLevel(), logging.WARNING)
        )
        self._core = HttpCore(
            self.kind.value,
            limiter=shared_limiter(f"bitrix24:{self.host}", rate, burst=BURST),
            retry=retry or RetryPolicy(max_retries=4, backoff=1.0),
            timeout=timeout,
            # every portal, a cloud one too: one rule for wherever a key goes
            transport=transport or guarded_transport(),
            max_bytes=MAX_ANSWER,
            total=4 * timeout,
        )
        self._currency: str | None = None
        self._preset: int | None = None
        self._preset_fields: frozenset[str] | None = None
        self._measures: dict[str, str] | None = None
        self._sections: dict[str, str] | None = None
        self._sections_unknown = False
        self._catalog_iblock: int | None = None
        # the webhook has no «catalog» scope (or the portal no product catalog): products are read
        # without stock, and the caller can tell the user which right to add
        self.stock_denied = False
        # ... because the portal has no such methods: a module to update, not a right to add
        self.stock_lacked = False
        # several pages of products did not come in one request: a page at a time then
        self._products_alone = False

    def __repr__(self) -> str:
        return f"Bitrix24(host={self.host!r})"

    async def aclose(self) -> None:
        await self._core.aclose()

    # --- transport ---

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """One REST method; the whole answer (``result``, ``total``, ``next``)."""
        return (await self._weighed(method, params))[0]

    async def _weighed(self, method: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
        """``call``, and at most how much memory the answer takes."""
        if not re.fullmatch(r"[a-z0-9_.]+", method):
            raise ValueError("not a REST method name")
        if self._tokens is None:
            resp = await self._post(method, params or {})
            return self._parse(method, resp), resp.extensions.get("weight", 0)
        token = await self._tokens.token()
        resp = await self._send_with(method, params, token)
        if _refused_as(resp, TOKEN_REFUSED):
            resp = await self._send_with(method, params, await self._tokens.refresh(token))
        return self._parse(method, resp), resp.extensions.get("weight", 0)

    async def _send_with(self, method: str, params: dict[str, Any] | None, token: str) -> httpx.Response:
        # the token goes in the body: an address may reach a log, a body never does
        self._spent.add(token)
        body = {**(params or {}), "auth": token}
        resp = await self._post(method, body)
        for attempt in range(1, min(self._core.retry.max_retries, BUSY_REPEATS) + 1):
            if not _refused_as(resp, (UNCHECKED,)):
                break
            await asyncio.sleep(self._core.retry.delay(attempt, None))
            resp = await self._post(method, body)
        return resp

    async def _post(self, method: str, body: dict[str, Any]) -> httpx.Response:
        def journal(at: datetime, ms: int, got: httpx.Response | str) -> None:
            if self._on_request is None:
                return
            status = None if isinstance(got, str) else got.status_code
            error = got if isinstance(got, str) else _error_code(got, self._spent)
            self._on_request(RestRequest(at, self.host, method, status, error, ms, _nested(method, body)))

        try:
            return await self._core.send(
                "POST",
                f"{self._base}/{method}.json",
                json=body,
                retry_if=_limit_answer,
                observe=journal,
                once=_makes(method, body),
            )
        except BlockedAddress:  # nothing was sent; the same words as for a portal that does not answer
            raise CrmUnavailable("unreachable", crm=self.kind.value) from None

    def _parse(self, method: str, resp: httpx.Response) -> dict[str, Any]:
        crm, status = self.kind.value, resp.status_code
        if 300 <= status < 400:
            raise CrmError(
                f"answered a redirect to {method}: check the webhook address", crm=crm, status=status
            )
        data = _json(resp)
        if not isinstance(data, dict):
            if status >= 500:
                raise CrmUnavailable(f"answered {status} to {method}", crm=crm, status=status)
            raise CrmError(f"answered {status} without JSON to {method}", crm=crm, status=status)
        if status < 400 and "error" not in data:
            return data
        code = _said(data.get("error"))
        code = _machine_code(code, self._spent) if code else ""
        said = _said(data.get("error_description")).strip()
        for secret in self._spent:
            said = said.replace(secret, "***")
        text = f"{method}: {said or code or status}"
        if code in NOT_NOW:
            raise CrmUnavailable(text, crm=crm, status=status, code=code)
        # a missing scope comes as 401 too: it is a right to add, not a webhook to replace
        if code in SCOPE_CODES or (status == 403 and code not in AUTH_CODES):
            raise CrmPermissionError(text, crm=crm, status=status, code=code)
        if code in AUTH_CODES or status == 401:
            raise CrmAuthError(text, crm=crm, status=status, code=code)
        if code == "QUERY_LIMIT_EXCEEDED":
            raise CrmRateLimited(text, crm=crm, status=status, code=code)
        if code == "ERROR_METHOD_NOT_FOUND":
            raise CrmUnsupported(text, crm=crm, status=status, code=LACKS + method)
        if "not found" in text.lower():
            raise CrmNotFound(text, crm=crm, status=status, code=code)
        if status >= 500:
            raise CrmUnavailable(text, crm=crm, status=status, code=code)
        raise CrmValidationError(text, crm=crm, status=status, code=code)

    async def account(self) -> AccountInfo:
        # an empty deal list proves the webhook is alive and has the crm scope
        await self._result("crm.deal.list", {"filter": {"ID": 0}, "select": ["ID"], "start": -1})
        return AccountInfo(self.host, self.host, f"https://{self.host}")

    def deal_link(self, account: AccountInfo, deal_id: str) -> str:
        return f"{account.web}/crm/deal/details/{record_id(deal_id, self.kind.value)}/"

    async def _result(self, method: str, params: dict[str, Any] | None = None) -> Any:
        return (await self.call(method, params)).get("result")

    async def _batch(
        self, cmds: dict[str, tuple[str, dict[str, Any]]], *, optional: frozenset[str] = frozenset()
    ) -> dict[str, Any]:
        """Up to 50 methods in one call (one request of the portal's two a second): the result of each by
        its key; one that failed raises as it would alone, an ``optional`` one gives its error instead."""
        return (await self._batch_pages(cmds, optional))[0]

    async def _batch_pages(
        self, cmds: dict[str, tuple[str, dict[str, Any]]], optional: frozenset[str]
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        """``_batch``, where the next page of each list starts, and at most how much memory the answer
        takes."""
        if not cmds:
            return {}, {}, 0
        for method, _ in cmds.values():
            if not re.fullmatch(r"[a-z0-9_.]+", method):
                raise ValueError("not a REST method name")
        data, weight = await self._weighed(
            "batch", {"halt": 0, "cmd": {k: f"{m}?{php_query(p)}" for k, (m, p) in cmds.items()}}
        )
        result = data.get("result")
        result = result if isinstance(result, dict) else {}
        errors = result.get("result_error")
        failed: dict[str, Any] = {}
        for key, (method, _) in cmds.items():
            error = errors.get(key) if isinstance(errors, dict) else None
            if error:
                body = error if isinstance(error, dict) else {"error": _said(error)}
                try:
                    self._parse(method, httpx.Response(400, json=body))
                except CrmError as exc:
                    if key not in optional:
                        raise
                    failed[key] = exc
        found, after = result.get("result"), result.get("result_next")
        return (
            (found if isinstance(found, dict) else {}) | failed,
            after if isinstance(after, dict) else {},
            weight,
        )

    async def _find(self, cmds: dict[str, tuple[str, dict[str, Any]]], number: str) -> dict[str, Any]:
        """A batch of searches. The answer to it is 200 even when the portal was too busy for one of them, so
        ``HttpCore`` does not repeat it: the tax fields left without an answer are asked again here, alone,
        while no company is found by the number."""
        found = await self._batch(cmds, optional=KZ_KEYS)
        for attempt in range(1, min(self._core.retry.max_retries, BUSY_REPEATS) + 1):
            late = {k: cmds[k] for k, got in found.items() if isinstance(got, CrmError) and _busy(got)}
            if not late or _tax_owners(found, number)[0]:
                break
            await asyncio.sleep(self._core.retry.delay(attempt, None))
            try:
                again = await self._batch(late, optional=KZ_KEYS)
            except (CrmRateLimited, CrmUnavailable):
                break  # what the other searches found still counts
            found = {k: got for k, got in found.items() if k not in late} | again
        return found

    def _keep(self, kept: list[int], weight: int) -> None:
        """Count what one reading of several answers leaves in memory: how many answers there are is the
        portal's word, so a reading over ``MAX_READING`` is refused."""
        kept[0] += weight
        if kept[0] > MAX_READING:
            raise self._core.too_large()

    async def _list(self, method: str, params: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        """The rows of a list, page by page: ``limit`` of them, as many pages as those take (a portal may name
        a next page for ever) and no more than one reading may leave in memory."""
        rows: list[dict[str, Any]] = []
        start: Any = 0
        kept = [0]
        for _ in range(limit // PAGE + 2):
            if start is None or len(rows) >= limit:
                break
            data, weight = await self._weighed(method, {**params, "start": start})
            self._keep(kept, weight)
            rows += _rows_of(data.get("result"))
            start = ref(data.get("next"))
        return rows[:limit]

    async def _lists(self, asks: dict[str, Ask], kept: list[int]) -> dict[str, list[dict[str, Any]]]:
        """``_list`` for many lists at once, ``LISTS`` of them a request: the rows of each by its key."""
        rows: dict[str, list[dict[str, Any]]] = {key: [] for key in asks}
        start: dict[str, Any] = dict.fromkeys(asks, 0)
        for page in range(max((limit // PAGE + 2 for _, _, limit in asks.values()), default=0)):
            due = [
                key
                for key, (_, _, limit) in asks.items()
                if start[key] is not None and len(rows[key]) < limit and page < limit // PAGE + 2
            ]
            for i in range(0, len(due), LISTS):
                keys = due[i : i + LISTS]
                cmds = {key: (asks[key][0], {**asks[key][1], "start": start[key]}) for key in keys}
                found, after = await self._pages(cmds, kept)
                for key in keys:
                    rows[key] += _rows_of(found.get(key))
                    start[key] = ref(after.get(key))
        return {key: got[: asks[key][2]] for key, got in rows.items()}

    async def _pages(
        self, cmds: dict[str, tuple[str, dict[str, Any]]], kept: list[int]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """A page of each list in one batch, in two halves when that is too large an answer. A list the portal
        was too busy for is asked again, as ``HttpCore`` asks one that is a request of its own; one that fails
        for good raises as it would alone."""
        try:
            found, after, weight = await self._batch_pages(cmds, frozenset(cmds))
        except CrmUnavailable as exc:
            if exc.code != ANSWER_TOO_LARGE or len(cmds) == 1:
                raise
            halves = list(cmds.items())
            half = len(halves) // 2
            found, after = await self._pages(dict(halves[:half]), kept)
            more, further = await self._pages(dict(halves[half:]), kept)
            return found | more, after | further
        self._keep(kept, weight)
        repeats = min(self._core.retry.max_retries, BUSY_REPEATS)
        attempt = 0
        while failed := {key: got for key in cmds if isinstance(got := found.get(key), CrmError)}:
            for_good = [exc for exc in failed.values() if not _busy(exc)]
            attempt += 1
            if for_good or attempt > repeats:
                raise (for_good or list(failed.values()))[0]
            await asyncio.sleep(self._core.retry.delay(attempt, None))
            again, further, weight = await self._batch_pages({k: cmds[k] for k in failed}, frozenset(failed))
            self._keep(kept, weight)
            found = {k: got for k, got in found.items() if k not in failed} | again
            after = after | further
        return found, after

    async def _base_currency(self) -> str | None:
        """The portal's own currency; None where it does not say: a guess could price a deal in another."""
        if self._currency is None:
            try:
                self._currency = cut(await self._result("crm.currency.base.get"))
            except CrmUnsupported:
                self._currency = await self._listed_currency()
        return self._currency or None

    async def _listed_currency(self) -> str:
        """The currency the list marks as the base one (crm/currency/crm-currency-list.md)."""
        try:
            rows = _items(await self._result("crm.currency.list"))
        except CrmUnsupported:
            return ""
        return next((cut(r.get("CURRENCY")) for r in rows if r.get("BASE") == "Y"), "")

    def _made(self, result: Any) -> str:
        """The id of a record just made."""
        made = ref(result)
        if made is None:
            raise bad_answer(self.kind.value)
        return made

    async def _add(
        self, method: str, params: dict[str, Any], look: Callable[[datetime], Awaitable[str | None]]
    ) -> str:
        """A record made once (``CRM._once``)."""

        async def make() -> str:
            result = await self._result(method, params)
            return self._made(result.get("id") if isinstance(result, dict) else result)

        return await self._once(make, look)

    async def _lately(
        self,
        method: str,
        flt: dict[str, Any],
        fields: list[str],
        since: datetime,
        same: Callable[[dict[str, Any]], bool],
        *,
        made: str = "DATE_CREATE",
        limit: int = 4 * PAGE,
    ) -> str | None:
        """The record of a list made since a moment that is the ``same``. The values are compared here again:
        a portal passes over a filter it does not know."""
        rows = await self._list(
            method, {"filter": flt, "select": ["ID", made, *fields], "order": {"ID": "DESC"}}, limit
        )
        return next(iter(self._new(rows, since, lambda r: _dt(r.get(made)), same)), None)

    # --- companies and contacts ---

    async def find_company(self, company: CompanyIn) -> str | None:
        known = ["RQ_INN"]
        if company.inn:
            number = digits(company.inn)
            ids, known, late = _tax_owners(await self._find(_tax_search(number), number), number)
            if late is not None and not ids:
                raise late  # a company made now could be a second one
            if ids:
                return str(min(ids))
        rows = await self._list(
            "crm.company.list",
            {"filter": {"TITLE": company.name}, "select": ["ID", "TITLE"], "order": {"ID": "ASC"}},
            5000,
        )
        ids = sorted(int(r["ID"]) for r in rows if same_name(cut(r.get("TITLE")), company.name))
        if ids and company.inn:
            ids = await self._not_another(ids, company.inn, known)
        return str(ids[0]) if ids else None

    async def _not_another(self, ids: list[int], inn: str, known: list[str]) -> list[int]:
        """A name match counts only when the company has no tax number or the same one."""
        reqs = await self._tax_of(ids, known)
        other = {int(r["ENTITY_ID"] or 0) for r in reqs if set(_tax_numbers(r)) - {digits(inn)}}
        return [i for i in ids if i not in other]

    async def _tax_of(self, ids: list[int], known: list[str]) -> list[dict[str, Any]]:
        """The tax numbers of companies, in the fields the portal answered about."""
        flt = {"ENTITY_TYPE_ID": 4, "ENTITY_ID": ids}
        try:
            return await self._list(
                "crm.requisite.list", {"filter": flt, "select": ["ENTITY_ID", *known]}, 5000
            )
        except CrmError as exc:
            if known == ["RQ_INN"] or _busy(exc):
                raise
        return await self._list(
            "crm.requisite.list", {"filter": flt, "select": ["ENTITY_ID", "RQ_INN"]}, 5000
        )

    async def _tax_field(self, preset: int, number: str) -> str:
        """The field for a tax number in this preset, the one its card shows. The preset names the country,
        never the length: 12 digits are an INN of a Russian sole proprietor as well. The length only rules a
        field out: a longer number does not fit, and a shorter one is no BIN and goes to the INN when it is
        there. RQ_INN, as before, when the portal does not list the fields or lists none of ours."""
        if self._preset_fields is None:
            try:
                rows = await self._result("crm.requisite.preset.field.list", {"preset": {"ID": preset}})
            except CrmError:  # the company is made already: its number must not be lost with it
                rows = None
            # an object with number keys when fields were deleted from the preset (the method's page)
            self._preset_fields = frozenset(cut(r.get("FIELD_NAME")) for r in _items(rows))
        has = self._preset_fields
        if len(number) == KZ_DIGITS or (len(number) < KZ_DIGITS and "RQ_INN" not in has):
            return next((f for f in ("RQ_BIN", "RQ_IIN") if f in has), "RQ_INN")
        return "RQ_INN"

    async def _org_preset(self) -> int | None:
        if self._preset is None:
            presets = await self._result(
                "crm.requisite.preset.list", {"select": ["ID", "ENTITY_TYPE_ID", "XML_ID"]}
            )
            ids = [int(p["ID"]) for p in _items(presets)]
            self._preset = min(ids) if ids else 0
        return self._preset or None

    async def create_company(self, company: CompanyIn) -> str:
        fields: dict[str, Any] = {"TITLE": company.name}
        if company.phone:
            fields["PHONE"] = [{"VALUE": company.phone, "VALUE_TYPE": "WORK"}]
        if company.email:
            fields["EMAIL"] = [{"VALUE": company.email, "VALUE_TYPE": "WORK"}]

        async def look(since: datetime) -> str | None:
            found = await self._lately(
                "crm.company.list",
                {"TITLE": company.name},
                ["TITLE"],
                since,
                lambda r: same_name(cut(r.get("TITLE")), company.name),
            )
            if (
                found
                and company.inn
                and not await self._not_another([int(found)], company.inn, list(TAX_FIELDS.values()))
            ):
                return None
            return found

        company_id = await self._add("crm.company.add", {"fields": fields}, look)
        preset = await self._org_preset() if company.inn else None
        if company.inn and preset:
            req = {
                "ENTITY_TYPE_ID": 4,
                "ENTITY_ID": int(company_id),
                "PRESET_ID": preset,
                "NAME": company.name,
            }
            number = digits(company.inn)
            field_name = await self._tax_field(preset, number)

            async def kept(_since: datetime) -> str | None:
                rows = await self._tax_of([int(company_id)], [field_name])
                return next((company_id for r in rows if number in _tax_numbers(r)), None)

            try:
                await self._add("crm.requisite.add", {"fields": {**req, field_name: number}}, kept)
            except CrmError as exc:
                if field_name == "RQ_INN" or _busy(exc):
                    raise
                await self._add("crm.requisite.add", {"fields": {**req, "RQ_INN": number}}, kept)
        return company_id

    async def find_companies(
        self,
        *,
        inn: str | None = None,
        domain: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        name: str | None = None,
        limit: int = 20,
    ) -> list[CompanyHit]:
        # live 09.11: the INN lives in requisites; the site matches only as written in full («https://x»), so
        # every way of writing it is asked at once; mail and phone through the duplicate finder; «%WEB»,
        # «%EMAIL» and «%PHONE» filters are ignored by the portal and give every company, never used here
        # the portal answers two requests a second: every search goes in one batch, the reading in a second
        keys = lookup_keys(inn=inn, domain=domain, email=email, phone=phone, name=name)
        cmds: dict[str, tuple[str, dict[str, Any]]] = {}
        if keys.get("inn"):
            cmds |= _tax_search(keys["inn"])
        if keys.get("domain"):
            sites = [
                f"{scheme}{www}{keys['domain']}"
                for scheme in ("https://", "http://", "")
                for www in ("", "www.")
            ]
            cmds["domain"] = ("crm.company.list", {"filter": {"WEB": sites}, "select": ["ID", "WEB"]})
        for kind, value in (("EMAIL", keys.get("email")), ("PHONE", keys.get("phone"))):
            if value:
                cmds[kind.lower()] = (
                    "crm.duplicate.findbycomm",
                    {"entity_type": "COMPANY", "type": kind, "values": [value]},
                )
        if keys.get("name"):
            cmds["name"] = (
                "crm.company.list",
                {"filter": {"%TITLE": keys["name"]}, "select": ["ID"], "order": {"ID": "ASC"}},
            )
        found = await self._find(cmds, keys.get("inn", ""))
        ids, _, late = _tax_owners(found, keys.get("inn", ""))
        # the site again by its host: a portal that ignored the filter would give its first 50 companies
        ids += [
            int(r["ID"])
            for r in _rows(found, "domain")
            if any(host(w["VALUE"]) == keys.get("domain") for w in r.get("WEB") or [])
        ]
        for kind in ("email", "phone"):
            dup = found.get(kind)
            if isinstance(dup, dict):
                ids += _numbers(dup.get("COMPANY"))
        ids += [int(r["ID"]) for r in _rows(found, "name")]
        wanted = list(dict.fromkeys(ids))[:limit]
        if late is not None and not wanted:
            raise late
        if not wanted:
            return []
        read = await self._batch(
            {
                "rows": (
                    "crm.company.list",
                    {"filter": {"ID": wanted}, "select": ["ID", "TITLE", "WEB", "EMAIL", "PHONE"]},
                ),
                # each field on its own: a portal that refuses one still gives the others
                **{
                    key: (
                        "crm.requisite.list",
                        {
                            "filter": {"ENTITY_TYPE_ID": 4, "ENTITY_ID": wanted},
                            "select": ["ENTITY_ID", name],
                        },
                    )
                    for key, name in TAX_FIELDS.items()
                },
            },
            optional=KZ_KEYS,
        )
        inns: dict[str, str] = {}
        for key in TAX_FIELDS:
            for r in _rows(read, key):
                for number in _tax_numbers(r):
                    # of several numbers of a company the one asked for: the caller compares it
                    if r.get("ENTITY_ID") and (number == keys.get("inn") or r["ENTITY_ID"] not in inns):
                        inns[r["ENTITY_ID"]] = number

        def values(row: dict[str, Any], key: str) -> tuple[str, ...]:
            return tuple(v["VALUE"] for v in row.get(key) or [] if v["VALUE"])

        by_id = {r["ID"]: r for r in _rows(read, "rows")}
        return [
            CompanyHit(
                cid,
                cut(row.get("TITLE")),
                inn=inns.get(cid),
                phones=values(row, "PHONE"),
                emails=values(row, "EMAIL"),
                web=tuple(w for w in values(row, "WEB") if host(w)),
            )
            for cid in map(str, wanted)
            if (row := by_id.get(cid)) is not None
        ]

    async def users(self) -> list[User]:
        rows = await self._result("user.get", {"FILTER": {"ACTIVE": True}})
        return [User(u["ID"], _person(u) or u["ID"]) for u in _items(rows)]

    async def _duplicates(self, kind: str, value: str) -> list[int]:
        found = await self._result(
            "crm.duplicate.findbycomm", {"entity_type": "CONTACT", "type": kind, "values": [value]}
        )
        return _numbers(found.get("CONTACT")) if isinstance(found, dict) else []

    async def find_contact(self, contact: ContactIn) -> str | None:
        if contact.email:
            ids = await self._duplicates("EMAIL", contact.email.strip())
            if ids:
                return str(min(ids))
        if len(digits(contact.phone)) >= 7:
            ids = await self._duplicates("PHONE", digits(contact.phone))
            if ids:
                return str(min(ids))
        return None

    async def link_contact(self, contact_id: str, company_id: str) -> bool:
        crm = self.kind.value
        contact, company = int(record_id(contact_id, crm)), int(record_id(company_id, crm))
        if await self._result("crm.contact.company.items.get", {"id": contact}):
            return False

        async def make() -> bool:
            await self._result("crm.contact.company.add", {"id": contact, "fields": {"COMPANY_ID": company}})
            return True

        async def look(_since: datetime) -> bool | None:
            rows = _items(await self._result("crm.contact.company.items.get", {"id": contact}))
            return any(r.get("COMPANY_ID") == str(company) for r in rows) or None

        return await self._once(make, look)

    async def create_contact(self, contact: ContactIn, *, company_id: str | None = None) -> str:
        fields: dict[str, Any] = {"NAME": contact.name}
        if contact.email:
            fields["EMAIL"] = [{"VALUE": contact.email.strip(), "VALUE_TYPE": "WORK"}]
        if contact.phone:
            fields["PHONE"] = [{"VALUE": contact.phone, "VALUE_TYPE": "WORK"}]
        if company_id:
            fields["COMPANY_ID"] = int(company_id)

        def same(row: dict[str, Any]) -> bool:
            if contact.email or contact.phone:
                return (
                    not contact.email or any(same_email(v["VALUE"], contact.email) for v in row["EMAIL"])
                ) and (not contact.phone or any(same_phone(v["VALUE"], contact.phone) for v in row["PHONE"]))
            return same_name(cut(row.get("NAME")), contact.name)

        async def look(since: datetime) -> str | None:
            return await self._lately(
                "crm.contact.list",
                {"EMAIL": contact.email.strip()} if contact.email else {"NAME": contact.name},
                ["NAME", "EMAIL", "PHONE"],
                since,
                lambda r: same({"EMAIL": [], "PHONE": [], **r}),
            )

        return await self._add("crm.contact.add", {"fields": fields}, look)

    # --- catalog ---

    async def _measure_names(self) -> dict[str, str]:
        """Measure id -> symbol."""
        if self._measures is None:
            try:
                rows = _items(await self._result("crm.measure.list"))
            except CrmUnsupported:  # products without units
                rows = []
            self._measures = {
                m["ID"]: cut(m.get("SYMBOL_RUS") or m.get("SYMBOL") or m.get("CODE")) for m in rows
            }
        return self._measures

    async def _section_names(self) -> dict[str, str]:
        """Product section id -> name."""
        if self._sections is None:
            try:
                rows = await self._list("crm.productsection.list", {"select": ["ID", "NAME"]}, 500)
            except CrmUnsupported:  # products without categories
                rows, self._sections_unknown = [], True
            self._sections = {r["ID"]: cut(r.get("NAME")) for r in rows}
        return self._sections

    async def _catalog_id(self) -> int:
        if self._catalog_iblock is None:
            data = await self._result("catalog.catalog.list") or {}
            rows = _items(data.get("catalogs")) if isinstance(data, dict) else []
            main = [r for r in rows if r.get("productIblockId") is None]
            if not main:
                raise CrmUnsupported("no product catalog in this portal", crm=self.kind.value)
            self._catalog_iblock = int(main[0]["iblockId"])
        return self._catalog_iblock

    async def create_product(self, product: ProductIn) -> str:
        fields: dict[str, Any] = {
            "NAME": product.name,
            "PRICE": float(product.price),
        }
        if currency := await self._base_currency():
            fields["CURRENCY_ID"] = currency
        if product.sku:
            fields["XML_ID"] = product.sku
        if product.description:
            fields["DESCRIPTION"] = product.description
        if product.unit and product.unit in self.UNITS:
            symbol = self.UNITS[product.unit]
            found = [i for i, sym in (await self._measure_names()).items() if sym == symbol]
            if found:
                fields["MEASURE"] = int(found[0])
        if product.category:
            sections = await self._section_names()
            section = next((i for i, n in sections.items() if n == product.category), None)
            # not made when the portal cannot list them: it could be the second of that name
            if section is None and not self._sections_unknown:

                async def listed(_since: datetime) -> str | None:
                    self._sections = None
                    names = await self._section_names()
                    return next((i for i, n in names.items() if n == product.category), None)

                section = await self._add(
                    "crm.productsection.add",
                    {"fields": {"NAME": product.category, "CATALOG_ID": await self._catalog_id()}},
                    listed,
                )
                sections[section] = product.category
            if section is not None:
                fields["SECTION_ID"] = int(section)

        async def look(since: datetime) -> str | None:
            return await self._lately(
                "crm.product.list",
                {"NAME": product.name},
                ["NAME", "PRICE", "XML_ID"],
                since,
                lambda r: (
                    same_name(cut(r.get("NAME")), product.name)
                    and dec(r.get("PRICE")) == product.price
                    and (not product.sku or r.get("XML_ID") == product.sku)
                ),
            )

        pid = await self._add("crm.product.add", {"fields": fields}, look)
        if product.stock is not None:
            await self._result(
                "catalog.product.update", {"id": int(pid), "fields": {"quantity": float(product.stock)}}
            )
        return pid

    async def _stock(self, ids: list[str]) -> dict[str, Decimal]:
        if not ids:
            return {}
        method, block = "catalog.product.list", await self._catalog_id()
        asks = [
            {
                "select": ["id", "iblockId", "quantity"],
                "filter": {"iblockId": block, "id": [int(i) for i in ids[at : at + PAGE]]},
            }
            for at in range(0, len(ids), PAGE)
        ]
        if len(asks) == 1:
            answers = [await self._result(method, asks[0])]
        else:
            found, _ = await self._pages({f"s{n}": (method, ask) for n, ask in enumerate(asks)}, [0])
            answers = list(found.values())
        rows = [r for data in answers if isinstance(data, dict) for r in _items(data.get("products"))]
        return {r["id"]: left for r in rows if (left := dec(r.get("quantity"))) is not None}

    async def _product_pages(
        self, params: dict[str, Any], start: int, pages: int
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Several pages of products in one batch, and where the next one starts. Each is asked for by the
        place it would have, and counts only when the page before it names that place as the next."""
        cmds = {
            f"p{at}": ("crm.product.list", {**params, "start": at})
            for at in range(start, start + pages * PAGE, PAGE)
        }
        found, after = await self._pages(cmds, [0])
        rows: list[dict[str, Any]] = []
        following: str | None = str(start)
        while following is not None and f"p{following}" in cmds:
            key = f"p{following}"
            del cmds[key]
            rows += _items(found.get(key))
            following = ref(after.get(key))
        return rows, following

    async def list_products(
        self, *, query: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Page[Product]:
        params: dict[str, Any] = {
            "select": [
                "ID",
                "NAME",
                "PRICE",
                "CURRENCY_ID",
                "XML_ID",
                "MEASURE",
                "SECTION_ID",
                "DESCRIPTION",
            ],
            "order": {"ID": "ASC"},
            "start": int(cursor or 0),
        }
        if query:
            params["filter"] = {"%NAME": query}
        start = params["start"]
        page: list[dict[str, Any]] | None = None
        following: str | None = None
        if limit >= 2 * PAGE and not self._products_alone:
            try:
                page, following = await self._product_pages(params, start, min(limit // PAGE, LISTS))
            except (CrmUnavailable, CrmUnsupported):  # the long texts of 200 products may be too much at once
                self._products_alone = True
        if page is None:
            data = await lighter(
                lambda select: self.call("crm.product.list", {**params, "select": select}),
                params["select"],
                "DESCRIPTION",
            )
            page, following = _items(data.get("result")), ref(data.get("next"))
        rows = page[:limit]
        measures = await self._measure_names() if any(r.get("MEASURE") for r in rows) else {}
        sections = await self._section_names() if any(r.get("SECTION_ID") for r in rows) else {}
        stock: dict[str, Decimal] = {}
        if not self.stock_denied:
            try:
                stock = await self._stock([r["ID"] for r in rows])
            except (CrmPermissionError, CrmUnsupported) as exc:
                self.stock_denied = True
                self.stock_lacked = lacked(exc.code) is not None
        items = tuple(
            Product(
                id=r["ID"],
                name=cut(r.get("NAME")),
                # XML_ID is the external code; Bitrix24 fills it with the ID when nothing was given
                sku=r.get("XML_ID") if r.get("XML_ID") != r["ID"] else None,
                price=dec(r.get("PRICE")),
                currency=cut(r.get("CURRENCY_ID")) or None,
                unit=measures.get(r.get("MEASURE") or "") or None,
                category=sections.get(r.get("SECTION_ID") or "") or None,
                description=r.get("DESCRIPTION") or None,
                stock=stock.get(r["ID"]),
            )
            for r in rows
        )
        # Bitrix24 pages by 50 from any offset: a smaller limit continues right after the last row
        if len(page) > limit:
            return Page(items, str(start + limit))
        return Page(items, following)

    # --- deals ---

    async def create_deal(self, deal: DealIn) -> CreatedDeal:
        fields: dict[str, Any] = {
            "TITLE": deal.title,
            "OPPORTUNITY": float(deal.amount),
            "IS_MANUAL_OPPORTUNITY": "Y",
        }
        if currency := deal.currency or await self._base_currency():
            fields["CURRENCY_ID"] = currency
        if deal.company_id:
            fields["COMPANY_ID"] = int(deal.company_id)
        if deal.contact_id:
            fields["CONTACT_ID"] = int(deal.contact_id)
        if deal.stage_id:
            if not re.fullmatch(r"[A-Z0-9_:]{1,50}", deal.stage_id):
                raise CrmValidationError("not a stage of Bitrix24", crm=self.kind.value)
            fields["STAGE_ID"] = deal.stage_id
            pipeline = re.match(r"C(\d{1,9}):", deal.stage_id)
            fields["CATEGORY_ID"] = int(pipeline.group(1)) if pipeline else 0
        if deal.responsible_id:
            fields["ASSIGNED_BY_ID"] = int(record_id(deal.responsible_id, self.kind.value))

        async def look(since: datetime) -> str | None:
            return await self._lately(
                "crm.deal.list",
                {"TITLE": deal.title},
                DEAL_FIELDS,
                since,
                lambda r: (
                    r["ID"] not in self.taken
                    and same_name(cut(r.get("TITLE")), deal.title)
                    and dec(r.get("OPPORTUNITY")) == round_money(deal.amount)
                    and int(r.get("COMPANY_ID") or 0) == int(deal.company_id or 0)
                    and int(r.get("CONTACT_ID") or 0) == int(deal.contact_id or 0)
                ),
            )

        deal_id = await self._add("crm.deal.add", {"fields": fields}, look)
        if deal.lines:
            rows = [
                {
                    "PRODUCT_ID": int(line.product_id) if line.product_id else 0,
                    "PRODUCT_NAME": line.name,
                    "PRICE": float(line.unit_price),
                    "QUANTITY": float(line.quantity),
                }
                for line in deal.lines
            ]
            await self._result("crm.deal.productrows.set", {"id": int(deal_id), "rows": rows})
        return CreatedDeal(deal_id)

    def _deal(self, row: dict[str, Any], lines: tuple[DealLine, ...] = ()) -> Deal:
        status = _semantic(row.get("STAGE_SEMANTIC_ID"))
        return Deal(
            id=row["ID"],
            title=cut(row.get("TITLE")),
            amount=dec(row.get("OPPORTUNITY")),
            currency=row.get("CURRENCY_ID") or None,
            status=status,
            created_at=_dt(row.get("DATE_CREATE")),
            closed_at=_dt(row.get("CLOSEDATE")) if row.get("CLOSED") == "Y" else None,
            lines=lines,
            stage_id=row.get("STAGE_ID") or None,
        )

    def _line(self, row: dict[str, Any]) -> DealLine:
        return DealLine(
            name=cut(row.get("PRODUCT_NAME")),
            quantity=counted(row.get("QUANTITY", 0), self.kind.value),
            unit_price=counted(row.get("PRICE", 0), self.kind.value),
            product_id=row["PRODUCT_ID"] if int(row.get("PRODUCT_ID") or 0) else None,
        )

    async def get_deal(self, deal_id: str) -> Deal:
        found = _items([await self._result("crm.deal.get", {"id": int(deal_id)})])
        if not found:
            raise bad_answer(self.kind.value)
        rows = _items(await self._result("crm.deal.productrows.get", {"id": int(deal_id)}))
        lines = tuple(self._line(r) for r in rows)
        return self._deal(found[0], lines)

    async def deal_history(
        self, *, company_id: str | None = None, contact_id: str | None = None, limit: int = 200
    ) -> list[Deal]:
        require_one(company_id, contact_id, self.kind.value)
        flt = {"COMPANY_ID": int(company_id)} if company_id else {"CONTACT_ID": int(contact_id or 0)}
        select = [
            "ID",
            "TITLE",
            "OPPORTUNITY",
            "CURRENCY_ID",
            "STAGE_SEMANTIC_ID",
            "CLOSED",
            "CLOSEDATE",
            "DATE_CREATE",
        ]
        rows = await self._list(
            "crm.deal.list", {"filter": flt, "select": select, "order": {"DATE_CREATE": "DESC"}}, limit
        )
        return [self._deal(r) for r in rows]

    # --- files, notes, tasks ---

    async def attach_file(self, deal_id: str, file: FileIn) -> str:
        fields = {
            "ENTITY_ID": int(deal_id),
            "ENTITY_TYPE": "deal",
            "COMMENT": file.name,
            "FILES": [[file.name, base64.b64encode(file.content).decode()]],
        }
        return await self._comment(deal_id, fields)

    async def _comment(self, deal_id: str, fields: dict[str, Any]) -> str:
        """A comment in the timeline of a deal, with a file or without."""

        async def look(since: datetime) -> str | None:
            return await self._lately(
                "crm.timeline.comment.list",
                {"ENTITY_ID": int(deal_id), "ENTITY_TYPE": "deal"},
                ["COMMENT"],
                since,
                lambda r: same_text(r.get("COMMENT"), fields["COMMENT"]),
                made="CREATED",
                limit=PAGE,  # long texts
            )

        return await self._add("crm.timeline.comment.add", {"fields": fields}, look)

    async def add_note(self, deal_id: str, text: str) -> str:
        # the timeline renders BBCode: a note quoting a person must not become a link or a picture there
        plain = text.translate(NO_BBCODE)
        fields = {"ENTITY_ID": int(deal_id), "ENTITY_TYPE": "deal", "COMMENT": plain}
        return await self._comment(deal_id, fields)

    async def add_task(self, deal_id: str, task: TaskIn) -> str:
        return await self._todo(2, int(deal_id), task)

    async def _todo(self, owner_type: int, owner_id: int, task: TaskIn) -> str:
        params: dict[str, Any] = {
            "ownerTypeId": owner_type,
            "ownerId": owner_id,
            "deadline": task.due.isoformat(timespec="seconds"),
            "title": task.text[:250],
            "description": task.text,
        }
        if task.responsible_id:
            params["responsibleId"] = int(record_id(task.responsible_id, self.kind.value))

        async def look(since: datetime) -> str | None:
            return await self._lately(
                "crm.activity.list",
                {"OWNER_TYPE_ID": owner_type, "OWNER_ID": owner_id},
                ["SUBJECT", "DESCRIPTION", "DEADLINE"],
                since,
                lambda r: (
                    same_text(r.get("DESCRIPTION") or r.get("SUBJECT"), task.text)
                    and same_due(_dt(r.get("DEADLINE")), task.due, since)
                ),
                made="CREATED",
            )

        return await self._add("crm.activity.todo.add", params, look)

    # --- the voice of a manager: find a deal, move it, add products ---

    async def stages(self) -> list[Stage]:
        try:
            data = await self._result("crm.category.list", {"entityTypeId": 2})
            categories = [(int(c["id"]), cut(c.get("name"))) for c in _items((data or {}).get("categories"))]
        except CrmUnsupported:  # a portal without pipelines of deals: the one default pipeline
            categories = [(0, "")]
        out: list[Stage] = []
        kept = [0]
        for cat, name in categories[:MAX_PIPELINES] or [(0, "")]:
            entity = "DEAL_STAGE" if cat == 0 else f"DEAL_STAGE_{cat}"
            data, weight = await self._weighed(
                "crm.status.list", {"filter": {"ENTITY_ID": entity}, "order": {"SORT": "ASC"}}
            )
            self._keep(kept, weight)
            out += [
                Stage(cut(r["STATUS_ID"]), cut(r.get("NAME")), _semantic(r.get("SEMANTICS")), name or None)
                for r in _items(data.get("result"))
            ]
        return out

    async def _titles(self, method: str, ids: set[str], name: Any) -> dict[str, str]:
        if not ids:
            return {}
        rows = await self._list(
            method, {"filter": {"ID": sorted(ids)}, "select": ["ID", "TITLE", "NAME", "LAST_NAME"]}, 50
        )
        return {r["ID"]: name(r) for r in rows}

    async def find_deals(self, query: str, *, limit: int = 8) -> list[DealHit]:
        return (await self.find_deals_each([query], limit=limit))[0]

    async def find_deals_each(self, queries: Sequence[str], *, limit: int = 8) -> list[list[DealHit]]:
        """Three steps for all the names together, each a batch or a few: the deals, companies and contacts
        that hold a name, the deals of those companies and contacts, the names to show with every deal."""
        texts = [search_text(query) for query in queries]
        asked = [text for text in dict.fromkeys(texts) if len(text) >= 2]
        kept = [0]
        holding: dict[str, Ask] = {}
        for n, text in enumerate(asked):
            titled = {"filter": {"%TITLE": text}}
            holding[f"title{n}"] = ("crm.deal.list", {**titled, "select": DEAL_FIELDS}, limit)
            holding[f"company{n}"] = ("crm.company.list", {**titled, "select": ["ID"]}, 10)
            words = text.split()
            filters: list[dict[str, str]] = [{"%NAME": text}, {"%LAST_NAME": text}]
            if len(words) >= 2:
                filters.append({"%NAME": words[0], "%LAST_NAME": words[-1]})
            for i, flt in enumerate(filters):
                holding[f"contact{n}.{i}"] = ("crm.contact.list", {"filter": flt, "select": ["ID"]}, 10)
        found = await self._lists(holding, kept)
        theirs: dict[str, Ask] = {}
        for n in range(len(asked)):
            people = [row for i in range(3) for row in found.get(f"contact{n}.{i}", [])]
            for by, key, owners in (
                ("company", "COMPANY_ID", found[f"company{n}"]),
                ("contact", "CONTACT_ID", people),
            ):
                if ids := [int(i) for i in dict.fromkeys(row["ID"] for row in owners)]:
                    theirs[f"of {by}{n}"] = (
                        "crm.deal.list",
                        {"filter": {key: ids}, "select": DEAL_FIELDS},
                        limit,
                    )
        found |= await self._lists(theirs, kept)
        groups = {
            text: {
                "title": found[f"title{n}"],
                "company": found.get(f"of company{n}", []),
                "contact": found.get(f"of contact{n}", []),
            }
            for n, text in enumerate(asked)
        }
        names = await self._called([r for by in groups.values() for rows in by.values() for r in rows], kept)

        def hit(by: str, r: dict[str, Any]) -> DealHit:
            return DealHit(
                r["ID"],
                cut(r.get("TITLE")),
                names.get(("COMPANY_ID", r.get("COMPANY_ID"))),
                names.get(("CONTACT_ID", r.get("CONTACT_ID"))),
                r.get("STAGE_ID") or None,
                dec(r.get("OPPORTUNITY")),
                _semantic(r.get("STAGE_SEMANTIC_ID")),
                by,
            )

        return [
            hits_in_order([[hit(by, r) for r in rows] for by, rows in groups.get(text, {}).items()], limit)
            for text in texts
        ]

    async def _called(self, deals: list[dict[str, Any]], kept: list[int]) -> dict[tuple[str, Any], str]:
        """The names of the companies and contacts of these deals, by the field of a deal and the id in it."""
        asks: dict[str, Ask] = {}
        for key, method in (("COMPANY_ID", "crm.company.list"), ("CONTACT_ID", "crm.contact.list")):
            ids = sorted({r[key] for r in deals if int(r.get(key) or 0)})
            for i in range(0, len(ids), PAGE):
                params = {"filter": {"ID": ids[i : i + PAGE]}, "select": ["ID", "TITLE", "NAME", "LAST_NAME"]}
                asks[f"{key} {i}"] = (method, params, PAGE)
        return {
            (key, r["ID"]): cut(r.get("TITLE")) if key == "COMPANY_ID" else _person(r)
            for ask, rows in (await self._lists(asks, kept)).items()
            for key in [ask.partition(" ")[0]]
            for r in rows
        }

    async def update_deal(self, deal_id: str, update: DealUpdate) -> None:
        positive(update, self.kind.value)
        fields: dict[str, Any] = {}
        if update.stage_id is not None:
            if not re.fullmatch(r"[A-Z0-9_:]{1,50}", update.stage_id):
                raise CrmValidationError("not a stage of Bitrix24", crm=self.kind.value)
            fields["STAGE_ID"] = update.stage_id
        if update.amount is not None:
            # without the manual flag the amount is counted again from the product rows (checked live)
            fields |= {"OPPORTUNITY": float(update.amount), "IS_MANUAL_OPPORTUNITY": "Y"}
        if update.close_date is not None:
            fields["CLOSEDATE"] = update.close_date.isoformat()
        if fields:
            await self._result(
                "crm.deal.update", {"id": int(record_id(deal_id, self.kind.value)), "fields": fields}
            )

    async def add_lines(self, deal_id: str, lines: tuple[DealLine, ...]) -> None:
        catalog_lines(lines, self.kind.value)
        owner = int(record_id(deal_id, self.kind.value))
        # a row carries no time: one whose answer was lost is known by a row more of its kind than before
        had: Counter[RowKind] | None = None
        with contextlib.suppress(CrmUnsupported):
            had = await self._row_counts(owner)
        for line in lines:
            kind = (str(int(str(line.product_id))), line.quantity, round_money(line.unit_price))
            if had is not None:
                had[kind] += 1
            fields = {
                "ownerType": "D",
                "ownerId": owner,
                "productId": int(str(line.product_id)),
                "price": float(line.unit_price),
                "quantity": float(line.quantity),
            }

            async def make(fields: dict[str, Any] = fields) -> bool:
                await self._result("crm.item.productrow.add", {"fields": fields})
                return True

            async def look(_since: datetime, kind: RowKind = kind) -> bool | None:
                return (had is not None and (await self._row_counts(owner))[kind] >= had[kind]) or None

            await self._once(make, look)

    async def _row_counts(self, deal: int) -> Counter[RowKind]:
        rows = _items(await self._result("crm.deal.productrows.get", {"id": deal}))
        lines = [self._line(r) for r in rows]
        return Counter((x.product_id or "", x.quantity, round_money(x.unit_price)) for x in lines)

    # --- cleanup ---

    # --- win-back: purchases and tasks on a client ---

    async def purchases(
        self,
        *,
        company_id: str | None = None,
        contact_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        lines: bool = True,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[Purchase]:
        """Won deals are the success semantics of every pipeline; ``CLOSEDATE`` is a date of the portal and
        sorts the list (checked live 10.11); products come in ``batch`` calls of 50 deals."""
        crm = self.kind.value
        at_most_one(company_id, contact_id, crm)
        flt: dict[str, Any] = {"STAGE_SEMANTIC_ID": "S"}
        if company_id:
            flt["COMPANY_ID"] = int(record_id(company_id, crm))
        if contact_id:
            flt["CONTACT_ID"] = int(record_id(contact_id, crm))
        if since:
            flt[">=CLOSEDATE"] = aware(since).isoformat(timespec="seconds")
        if until:
            flt["<CLOSEDATE"] = aware(until).isoformat(timespec="seconds")
        select = [
            "ID",
            "TITLE",
            "OPPORTUNITY",
            "CURRENCY_ID",
            "STAGE_ID",
            "STAGE_SEMANTIC_ID",
            "CLOSED",
            "CLOSEDATE",
            "DATE_CREATE",
            "COMPANY_ID",
            "CONTACT_ID",
        ]
        params = {"filter": flt, "select": select, "order": {"CLOSEDATE": "DESC", "ID": "DESC"}}
        next_cursor: str | None = None
        if company_id or contact_id:
            rows = await self._list("crm.deal.list", params, limit)
        else:
            data = await self.call("crm.deal.list", {**params, "start": int(cursor or 0)})
            result = data.get("result")
            rows = _items(result[:PAGE]) if isinstance(result, list) else []
            next_cursor = ref(data.get("next"))
        rows = [r for r in rows if in_period(_dt(r.get("CLOSEDATE")), since, until)]
        products: dict[str, tuple[DealLine, ...]] = {}
        kept = [0]
        for i in range(0, len(rows) if lines else 0, 50):
            products |= await self._lines_of([r["ID"] for r in rows[i : i + 50]], kept)
        out: list[Purchase] = []
        for r in rows:
            deal = self._deal(r)
            out.append(
                Purchase(
                    deal_id=deal.id,
                    title=cut(deal.title),
                    closed_at=_dt(r.get("CLOSEDATE")) or datetime.min,
                    amount=deal.amount,
                    currency=cut(deal.currency) or None,
                    company_id=r["COMPANY_ID"] if int(r.get("COMPANY_ID") or 0) else None,
                    contact_id=r["CONTACT_ID"] if int(r.get("CONTACT_ID") or 0) else None,
                    lines=products.get(r["ID"], ()),
                )
            )
        return Page(tuple(out), next_cursor)

    async def _lines_of(self, deals: list[str], kept: list[int]) -> dict[str, tuple[DealLine, ...]]:
        """The products of up to 50 deals in one request, in two halves when that is too large an answer.
        ``kept``: at most how much memory the lines of the whole reading take; over ``MAX_READING`` it is an
        error, since a reader that misses some of the purchases concludes wrongly."""
        try:
            found = await self._batch({f"d{i}": ("crm.deal.productrows.get", {"id": int(i)}) for i in deals})
        except CrmUnavailable as exc:
            if exc.code != ANSWER_TOO_LARGE or len(deals) == 1:
                raise
            half = len(deals) // 2
            return await self._lines_of(deals[:half], kept) | await self._lines_of(deals[half:], kept)
        out: dict[str, tuple[DealLine, ...]] = {}
        for i in deals:
            rows = _rows(found, f"d{i}")
            self._keep(kept, sum(LINE_WEIGHT + 4 * len(cut(x.get("PRODUCT_NAME"))) for x in rows))
            out[i] = tuple(self._line(x) for x in rows)
        return out

    @staticmethod
    def _owner_type(company_id: str | None, contact_id: str | None, crm: str) -> tuple[int, int]:
        """CRM entity type of a company (4) or a contact (3), and its id."""
        require_one(company_id, contact_id, crm)
        if company_id:
            return 4, int(record_id(company_id, crm))
        return 3, int(record_id(contact_id, crm))

    async def add_client_task(
        self, task: TaskIn, *, company_id: str | None = None, contact_id: str | None = None
    ) -> str:
        owner_type, owner_id = self._owner_type(company_id, contact_id, self.kind.value)
        return await self._todo(owner_type, owner_id, task)

    async def client_tasks(
        self, *, company_id: str | None = None, contact_id: str | None = None
    ) -> list[ClientTask]:
        owner_type, owner_id = self._owner_type(company_id, contact_id, self.kind.value)
        flt = {"OWNER_TYPE_ID": owner_type, "OWNER_ID": owner_id, "COMPLETED": "N"}
        # the description of a letter is its whole text; it only stands in for a missing subject
        rows = await lighter(
            lambda select: self._list("crm.activity.list", {"filter": flt, "select": select}, 200),
            ["ID", "SUBJECT", "DESCRIPTION", "DEADLINE"],
            "DESCRIPTION",
        )
        return [
            ClientTask(r["ID"], cut(r.get("SUBJECT") or r.get("DESCRIPTION")), _dt(r.get("DEADLINE")))
            for r in rows
        ]

    async def discard_task(self, task_id: str) -> None:
        with contextlib.suppress(CrmNotFound):
            await self._result("crm.activity.delete", {"id": int(record_id(task_id, self.kind.value))})

    async def client_names(self, ids: Iterable[str], *, contacts: bool = False) -> dict[str, str]:
        wanted = sorted({record_id(i, self.kind.value) for i in ids}, key=int)
        out: dict[str, str] = {}
        for n in range(0, len(wanted), 50):
            if contacts:
                out |= await self._titles(
                    "crm.contact.list",
                    set(wanted[n : n + 50]),
                    _person,
                )
            else:
                out |= await self._titles(
                    "crm.company.list", set(wanted[n : n + 50]), lambda r: cut(r.get("TITLE"))
                )
        return out

    async def _delete(self, method: str, ids: tuple[str, ...]) -> None:
        for i in ids:
            with contextlib.suppress(CrmNotFound):
                await self._result(method, {"id": int(i)})

    async def discard(self, leftovers: Leftovers) -> None:
        # the deal takes its to-dos and timeline with it
        await self._delete("crm.deal.delete", leftovers.deal_ids)
        await self._delete("crm.contact.delete", leftovers.contact_ids)
        await self._delete("crm.company.delete", leftovers.company_ids)
        await self._delete("crm.product.delete", leftovers.product_ids)
