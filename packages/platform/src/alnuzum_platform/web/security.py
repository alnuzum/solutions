"""Sessions without registration, CSRF, rate limits and response headers.

A session is a random id in a signed cookie. The database never sees the id itself: a connection's
``owner`` is a hash of it, so a leaked database row cannot be turned back into a cookie.

Inside a Bitrix24 portal our pages live in a frame, where a browser does not send the ``SameSite=Lax``
cookie. There the session rides a second cookie (``SameSite=None; Partitioned``) that the application page
issues after the portal proved itself; it names the portal, only that portal may frame the pages it opens,
and a top-level page (``Sec-Fetch-Dest: document``) never takes it.
"""

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

SESSION_DAYS = 30
_SID_BYTES = 32
_PORTAL_HOST = re.compile(r"[a-z0-9][a-z0-9.-]{3,250}")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _mac(secret: bytes, purpose: str, sid: str) -> str:
    return _b64(hmac.new(secret, f"{purpose}:{sid}".encode(), hashlib.sha256).digest())


class Sessions:
    def __init__(self, secret: str, *, secure: bool) -> None:
        self._secret = secret.encode()
        self.secure = secure
        # __Host- binds the cookie to this exact host over https: the stand cannot set it for prod
        self.cookie = "__Host-an_sid" if secure else "an_sid"
        self.frame_cookie = "__Host-an_fsid" if secure else "an_fsid"

    @staticmethod
    def new_sid() -> str:
        return secrets.token_urlsafe(_SID_BYTES)

    def sign(self, sid: str) -> str:
        return f"{sid}.{_mac(self._secret, 'sid', sid)}"

    def verify(self, value: str | None) -> str | None:
        """The session id of a cookie value, or None for a missing, forged or malformed one."""
        if not value or value.count(".") != 1:
            return None
        sid, sig = value.split(".")
        if len(sid) != 43 or not sid.isascii():
            return None
        expected = _mac(self._secret, "sid", sid)
        return sid if hmac.compare_digest(sig.encode("utf-8", "replace"), expected.encode()) else None

    def sign_frame(self, sid: str, portal: str) -> str:
        return f"{sid}!{portal}!{_mac(self._secret, 'frame', f'{sid}!{portal}')}"

    def verify_frame(self, value: str | None) -> tuple[str, str] | None:
        """(session id, portal host) of a frame cookie, or None for a missing, forged or malformed one."""
        if not value or value.count("!") != 2:
            return None
        sid, portal, sig = value.split("!")
        if len(sid) != 43 or not sid.isascii() or not _PORTAL_HOST.fullmatch(portal):
            return None
        expected = _mac(self._secret, "frame", f"{sid}!{portal}")
        if not hmac.compare_digest(sig.encode("utf-8", "replace"), expected.encode()):
            return None
        return sid, portal

    def sign_at(self, purpose: str, *fields: str) -> str:
        """What we say to ourselves in an address a self-hosted Bitrix24 portal posts its events to: the
        fields and our signature of them for one ``purpose``. Only the last field, the host, may have a dot;
        every character stands in an address as it is."""
        said = ".".join(fields)
        return f"{_mac(self._secret, purpose, said)}.{said}"

    def read_at(self, purpose: str, value: str, count: int) -> list[str] | None:
        """The ``count`` fields we signed for this purpose, or None for anything else."""
        if not value.isascii():
            return None
        sig, _, said = value.partition(".")
        fields = said.split(".", count - 1)
        expected = _mac(self._secret, purpose, said)
        return fields if hmac.compare_digest(sig, expected) and len(fields) == count else None

    def set_frame_cookie(self, response: Response, sid: str, portal: str) -> None:
        """A cookie of the portal's frame: sent there (``SameSite=None``) and kept apart from the top-level
        one (``Partitioned``: keyed by the portal's site). Written by hand: the cookie module of Python before
        3.14 has no ``Partitioned``. Without https there is no frame session at all."""
        if not self.secure:
            return
        value = self.sign_frame(sid, portal)
        response.raw_headers.append(
            (
                b"set-cookie",
                f"{self.frame_cookie}={value}; Max-Age={SESSION_DAYS * 86400}; Path=/; Secure; HttpOnly;"
                f" SameSite=None; Partitioned".encode("latin-1"),
            )
        )

    @staticmethod
    def owner(sid: str) -> str:
        return "s:" + hashlib.sha256(sid.encode()).hexdigest()[:48]

    def csrf(self, sid: str) -> str:
        return _mac(self._secret, "csrf", sid)

    def csrf_ok(self, sid: str, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(
            (token or "").encode("utf-8", "replace"), self.csrf(sid).encode()
        )

    def set_cookie(self, response: Response, sid: str) -> None:
        response.set_cookie(
            self.cookie,
            self.sign(sid),
            max_age=SESSION_DAYS * 86400,
            path="/",
            secure=self.secure,
            httponly=True,
            samesite="lax",
        )


class RateLimiter:
    """Fixed one-minute windows per client address, in the memory of this process."""

    def __init__(self, per_minute: int, post_per_minute: int) -> None:
        self.per_minute = per_minute
        self.post_per_minute = post_per_minute
        self._counts: dict[tuple[str, str, int], int] = defaultdict(int)
        self._window = 0

    @staticmethod
    def client(ip: str) -> str:
        """An IPv6 client usually holds a whole /64, so the /64 is one client."""
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.ipv4_mapped is not None:
                return str(addr.ipv4_mapped)
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return str(addr)

    def allow(self, ip: str, method: str, now: float | None = None) -> bool:
        ip = self.client(ip)
        window = int((now if now is not None else time.time()) // 60)
        if window != self._window:
            self._counts.clear()
            self._window = window
        self._counts[(ip, "all", window)] += 1
        if self._counts[(ip, "all", window)] > self.per_minute:
            return False
        if method == "POST":
            self._counts[(ip, "post", window)] += 1
            if self._counts[(ip, "post", window)] > self.post_per_minute:
                return False
        return True


def content_security_policy(
    frame: str | None = None, scripts: tuple[str, ...] = (), refused_in: str | None = None
) -> str:
    """No script at all: every page works with plain links and forms. ``frame``: the one portal that may
    show the page in its frame (the session's portal); nobody else may. ``scripts``: the sources of the one
    page that needs a script (the Bitrix24 installation step, which must call the portal's own library).
    ``refused_in``: the origin of a portal that gets nothing but the page saying why."""
    ancestors = f"https://{frame}" if frame else refused_in or "'none'"
    return "; ".join(
        (
            "default-src 'none'",
            *((f"script-src {' '.join(scripts)}",) if scripts else ()),
            "style-src 'self'",
            "font-src 'self'",
            "img-src 'self' data:",
            "form-action 'self'",
            f"frame-ancestors {ancestors}",
            "base-uri 'none'",
        )
    )


SECURITY_HEADERS = {
    "Content-Security-Policy": content_security_policy(),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}

Handler = Callable[[Request], Awaitable[Response]]
# exact paths outside the per-address limit (voice-to-crm's ``HOOK`` is the second)
UNLIMITED = frozenset({"/health", "/hooks/voice/telegram", "/hooks/bitrix24/events"})


def make_middleware(
    sessions_of: Callable[[Request], Sessions | None],
    limiter: RateLimiter,
    open_to: Callable[[str], bool] = lambda portal: True,
) -> Callable[[Request, Handler], Awaitable[Response]]:
    async def middleware(request: Request, call_next: Handler) -> Response:
        path = request.url.path
        # the Telegram webhook proves itself with its own secret and has its own quotas: Telegram's few shared
        # addresses must not run into the per-address limit. Neither must those of the Bitrix24 cloud, which
        # sends an event once: that route drops junk before the database and counts the rest itself. The
        # other CRM hooks go to the database on every request, so they stay under the limit
        if path not in UNLIMITED and not path.startswith("/static/"):
            ip = request.client.host if request.client else "?"
            if not limiter.allow(ip, request.method):
                return PlainTextResponse("Too many requests", status_code=429, headers={"Retry-After": "60"})
        sessions = sessions_of(request)
        request.state.sid = None
        request.state.issue_cookie = False
        # the portal whose frame this request lives in (from the frame cookie, or set by the application
        # page that has just verified the portal) and the session it issues the frame cookie for
        request.state.frame = None
        request.state.issue_frame = None
        request.state.scripts = ()
        request.state.refused_in = None
        request.state.indexed = False  # a page search engines may keep says so itself (``seo``)
        framed = False
        if sessions is not None:
            request.state.sid = sessions.verify(request.cookies.get(sessions.cookie))
            if request.state.sid is None and request.headers.get("sec-fetch-dest", "iframe") == "iframe":
                found = sessions.verify_frame(request.cookies.get(sessions.frame_cookie))
                if found is not None and open_to(found[1]):
                    request.state.sid, request.state.frame = found
                    framed = True
        response = await call_next(request)
        # a new session gets its cookie; a known one has it renewed on every page, so it lasts
        # SESSION_DAYS from the last visit, not from the first. A frame session renews its own cookie and
        # never gets the top-level one
        is_page = response.headers.get("content-type", "").startswith("text/html")
        if sessions is not None and request.state.issue_frame and request.state.frame:
            sessions.set_frame_cookie(response, request.state.issue_frame, request.state.frame)
        elif sessions is not None and framed and is_page and request.state.sid:
            sessions.set_frame_cookie(response, request.state.sid, str(request.state.frame))
        elif sessions is not None and request.state.sid and (request.state.issue_cookie or is_page):
            sessions.set_cookie(response, request.state.sid)
        if request.state.frame or request.state.refused_in:
            response.headers["Content-Security-Policy"] = content_security_policy(
                request.state.frame, request.state.scripts, request.state.refused_in
            )
        if not request.state.indexed and not path.startswith("/static/"):
            response.headers["X-Robots-Tag"] = "noindex"
        for name, value in SECURITY_HEADERS.items():
            if name == "X-Frame-Options" and (request.state.frame or request.state.refused_in):
                continue  # frame-ancestors names the portal; X-Frame-Options cannot name one
            response.headers.setdefault(name, value)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store"
        elif path.startswith("/static/"):
            # styles, pictures, fonts: a browser asks again on every use and gets 304 while the file is
            # the same (StaticFiles gives an ETag and Last-Modified), so after a release no old CSS stays
            # beside a new page
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    return middleware
