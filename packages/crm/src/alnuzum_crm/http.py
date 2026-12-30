"""Shared HTTP core: per-account rate limit, retries on 429/5xx and network errors.

A request that makes a record (``once``) is repeated only when the CRM certainly did not run it: no
connection, or a refusal for haste. With the answer lost it is ``UNCONFIRMED``, and the adapter looks for the
record (``CRM._once``).

The core never puts a URL or an exception text into its errors: a Bitrix24 webhook carries its
secret in the path, and httpx exception texts may quote the URL.

A server its customer runs (a self-hosted Bitrix24, an Odoo) may answer without end, a byte at a time or with
an archive that unpacks into gigabytes: ``max_bytes`` bounds the unpacked answer and ``total`` the whole
request, from the connection to the last byte (``timeout`` of httpx is for one read).
"""

import asyncio
import contextlib
import ssl
import time
import zlib
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from alnuzum_crm.errors import CrmUnavailable

USER_AGENT = "alnuzum-crm/0.1 (+https://github.com/alnuzum/solutions)"


class RateLimiter:
    """Sliding window: at most ``rate`` calls of ``acquire()`` per ``period`` seconds."""

    burst: int | None = None

    def __init__(self, rate: float, period: float = 1.0) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = rate
        self.period = period
        self._times: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._times and now - self._times[0] >= self.period:
                    self._times.popleft()
                if len(self._times) < self.rate:
                    self._times.append(now)
                    return
                await asyncio.sleep(self.period - (now - self._times[0]))

    def refused(self) -> None:
        """The account answered that it takes no more for now."""


class LeakyBucket(RateLimiter):
    """The way Bitrix24 counts (limits.md of github.com/bitrix-tools/b24-rest-docs): each call adds one, the
    level falls by ``rate`` a second, and a call that would raise it over ``burst`` waits. A quiet account
    takes ``burst`` calls at once, a busy one ``rate`` a second."""

    def __init__(self, rate: float, burst: int) -> None:
        super().__init__(rate)
        if burst < 1:
            raise ValueError("burst must be positive")
        self.burst: int = burst
        self._level = 0.0
        self._at = time.monotonic()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            self._level = max(0.0, self._level - (now - self._at) * self.rate) + 1
            self._at = now
            if self._level > self.burst:
                await asyncio.sleep((self._level - self.burst) / self.rate)

    def refused(self) -> None:
        # somebody else behind our address has filled the count of the account: no more bursts until it falls
        self._level, self._at = max(self._level, float(self.burst)), time.monotonic()


_limiters: dict[tuple[str, float], RateLimiter] = {}


def shared_limiter(key: str, rate: float, period: float = 1.0, *, burst: int | None = None) -> RateLimiter:
    """One limiter per CRM account in the process: every client of the account shares its limit. With
    ``burst`` it is a ``LeakyBucket``."""
    lim = _limiters.get((key, period))
    if lim is None or (lim.rate, lim.burst) != (rate, burst):
        lim = RateLimiter(rate, period) if burst is None else LeakyBucket(rate, burst)
        _limiters[(key, period)] = lim
    return lim


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    backoff: float = 0.5
    max_delay: float = 30.0
    statuses: frozenset[int] = field(default_factory=lambda: frozenset({429, 500, 502, 503, 504}))

    def delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after and retry_after.isascii() and retry_after.strip().isdigit():
            return min(float(retry_after), self.max_delay)
        return float(min(self.backoff * 2 ** (attempt - 1), self.max_delay))


#: told about every request that went out, a repeated one too: when it started, how many milliseconds it took,
#: and the answer or the class of the network error
Observer = Callable[[datetime, int, httpx.Response | str], None]


#: the largest answer taken from a server its customer runs, unpacked. One emoji makes its whole text four
#: bytes a character, as text and as the value in it: 4 MiB then take 32 MiB to parse (measured 25.12.2026)
MAX_ANSWER = 4 * 1024 * 1024
#: the most "{", "[" and "," in it, counted before it is parsed: each may open an object of its own, and 16
#: MiB of ``[[],[],…]`` parse into 362 MiB. With both limits reading and parsing the worst shape found takes
#: 54 MiB; 50 deals with 60 products each, the largest page an adapter asks for, have 99 thousand marks in
#: 2.2 MB
MAX_MARKS = 150_000
#: the most that may stay in memory from one reading of several answers
MAX_READING = 64 * 1024 * 1024
#: the code of ``CrmUnavailable`` for an answer over these limits
ANSWER_TOO_LARGE = "ANSWER_TOO_LARGE"
#: the code of ``CrmUnavailable`` when the server's certificate does not verify
BAD_CERTIFICATE = "BAD_CERTIFICATE"
#: the code of ``CrmUnavailable`` when a request that makes a record got no answer: the record may be there
UNCONFIRMED = "UNCONFIRMED"
#: no connection was made, so nothing was sent
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_ZIPPED = ("gzip", "x-gzip", "deflate")
# they describe the body as it was sent, not the unpacked one
_OF_THE_WIRE = (b"content-encoding", b"content-length", b"transfer-encoding")


class _Oversize(Exception):
    pass


def _marks(body: bytes) -> int:
    return body.count(b"{") + body.count(b"[") + body.count(b",")


async def _bounded(got: httpx.Response, limit: int) -> httpx.Response:
    """The answer read whole and unpacked, at most ``limit`` bytes of it, packed or not."""
    if got.is_stream_consumed:  # in memory already (a mock)
        if len(got.content) > limit:
            raise _Oversize
        return got
    encoding = got.headers.get("content-encoding", "identity").strip().lower()
    # httpx asks for gzip and deflate alone: a body under any other name (``utf-8``, ``none``) is not packed
    # 47: the header says whether it is gzip or zlib. httpx unpacks a piece whole, whatever it unpacks into
    unzip = zlib.decompressobj(47) if encoding in _ZIPPED else None
    body, wire = bytearray(), 0
    async for piece in got.aiter_raw():
        wire += len(piece)
        body += piece if unzip is None else unzip.decompress(piece, limit + 1 - len(body))
        if max(wire, len(body)) > limit:
            raise _Oversize
        if unzip is not None and unzip.eof:
            break
    headers = [(k, v) for k, v in got.headers.raw if k.lower() not in _OF_THE_WIRE]
    return httpx.Response(got.status_code, headers=headers, content=bytes(body), request=got.request)


def _bad_certificate(exc: BaseException | None) -> bool:
    while exc is not None:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


async def lighter[T](ask: Callable[[list[str]], Awaitable[T]], fields: list[str], heavy: str) -> T:
    """``ask`` for the fields; for the same without the ``heavy`` one (long texts) when that is too large."""
    try:
        return await ask(fields)
    except CrmUnavailable as exc:
        if exc.code != ANSWER_TOO_LARGE:
            raise
    return await ask([f for f in fields if f != heavy])


class HttpCore:
    def __init__(
        self,
        crm: str,
        *,
        limiter: RateLimiter,
        retry: RetryPolicy | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = "",
        max_bytes: int | None = None,
        total: float | None = None,
    ) -> None:
        """``max_bytes`` and ``total`` (seconds): for a server its customer runs, see the module."""
        self.crm = crm
        self.max_bytes = max_bytes
        self.total = total
        self.limiter = limiter
        self.retry = retry or RetryPolicy()
        #: how far the clock of the server is ahead of ours, by the ``Date`` of its last answer
        self.skew = timedelta()
        self.http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _fetch(self, method: str, url: str, **kw: Any) -> httpx.Response:
        if self.max_bytes is None:
            return await self.http.request(method, url, **kw)
        async with self.http.stream(method, url, **kw) as got:
            resp = await _bounded(got, self.max_bytes)
        marks = _marks(resp.content)
        if marks > MAX_MARKS:
            raise _Oversize
        # at most how many bytes it takes once parsed: four a character and 200 for each mark, more than any
        # shape measured
        resp.extensions["weight"] = 4 * len(resp.content) + 200 * marks
        return resp

    def too_large(self) -> CrmUnavailable:
        return CrmUnavailable("no usable answer (AnswerTooLarge)", crm=self.crm, code=ANSWER_TOO_LARGE)

    def _set_clock(self, resp: httpx.Response) -> None:
        with contextlib.suppress(ValueError, TypeError, OverflowError):
            date = parsedate_to_datetime(resp.headers.get("Date", "")[:64])
            self.skew = date.replace(tzinfo=date.tzinfo or UTC) - datetime.now(UTC)

    async def send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Any = None,
        json: Any = None,
        content: bytes | None = None,
        files: Any = None,
        retry_if: Callable[[httpx.Response], bool] | None = None,
        observe: Observer | None = None,
        once: bool = False,
    ) -> httpx.Response:
        """One request with pacing and retries; the last answer is returned whatever its status. ``retry_if``
        knows an answer that says the limit of the account is reached. What ``observe`` raises is dropped:
        watching a request never breaks it. ``once``: the request makes a record, see the module; a 5xx answer
        to it is returned as it came."""
        # nobody knows whether it was run
        lost = UNCONFIRMED if once else None

        def seen(got: httpx.Response | str) -> None:
            if observe is not None:
                with contextlib.suppress(Exception):
                    observe(at, round((time.monotonic() - started) * 1000), got)

        attempt = 0
        while True:
            await self.limiter.acquire()
            at, started = datetime.now(UTC), time.monotonic()
            try:
                async with asyncio.timeout(self.total):
                    resp = await self._fetch(
                        method, url, headers=headers, params=params, json=json, content=content, files=files
                    )
            except (TimeoutError, _Oversize, zlib.error) as exc:
                # not repeated: a server that answers so will do it again
                big = isinstance(exc, _Oversize)
                late = isinstance(exc, TimeoutError)
                what = "TotalTimeout" if late else "AnswerTooLarge" if big else "BadEncoding"
                seen(what)
                if big and not once:
                    raise self.too_large() from None
                raise CrmUnavailable(f"no usable answer ({what})", crm=self.crm, code=lost) from None
            except (httpx.TransportError, ssl.SSLError) as exc:  # the second: a broken record of TLS
                seen(type(exc).__name__)
                if _bad_certificate(exc):
                    raise CrmUnavailable(
                        "the certificate of the server is not valid", crm=self.crm, code=BAD_CERTIFICATE
                    ) from None
                sent = not isinstance(exc, _NOT_SENT)
                if attempt < self.retry.max_retries and not (once and sent):
                    attempt += 1
                    await asyncio.sleep(self.retry.delay(attempt, None))
                    continue
                raise CrmUnavailable(
                    f"unreachable ({type(exc).__name__})", crm=self.crm, code=lost if sent else None
                ) from None
            except asyncio.CancelledError:  # the caller stopped waiting: the request went out all the same
                seen("Cancelled")
                raise
            seen(resp)
            self._set_clock(resp)
            limited = retry_if is not None and retry_if(resp)
            if limited:
                self.limiter.refused()
            # 429 is a refusal as well; after any other failure the record may be there
            again = limited or resp.status_code in ({429} if once else self.retry.statuses)
            if again and attempt < self.retry.max_retries:
                attempt += 1
                await asyncio.sleep(self.retry.delay(attempt, resp.headers.get("Retry-After")))
                continue
            return resp
