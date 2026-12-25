"""Outbound requests to an address a user typed in or a portal named (Odoo, Bitrix24): public hosts only.

The address is checked twice: when the connection is saved (``check_public_url``, for a self-hosted Bitrix24
``bitrix24.check_portal``) and on every
TCP connect (``guarded_transport``), which resolves the host itself, refuses if any address is
not public, and connects to the address it checked. A DNS answer that changes between the check
and the connect (DNS rebinding) therefore cannot reach an internal address. TLS still verifies
the certificate against the host name.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx


class BlockedAddress(ValueError):
    """The address is not public, or not an https URL."""


class Unresolved(BlockedAddress):
    """The name has no address, now or at all."""


#: IPv6 forms that carry an IPv4 address (NAT64, 6to4, Teredo, IPv4-compatible): refused whole,
#: whatever IPv4 address they carry, since a translator on the way may reach an internal one
TUNNELLED = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("2002::/16"),
    ipaddress.IPv6Network("2001::/32"),
    ipaddress.IPv6Network("::/96"),
)


def is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif (
            addr.sixtofour is not None
            or addr.teredo is not None
            or any(addr in net for net in TUNNELLED)
            or addr.is_site_local
        ):
            return False
    return (
        addr.is_global
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
    )


#: names are looked up in threads of their own: a name server that is silent keeps one for as long as the
#: system waits for it, and the threads everything else resolves in are few (processors + 4)
_THREADS = ThreadPoolExecutor(16, thread_name_prefix="names")
#: the look-ups under way: a name asked about again waits for the same thread
_asked: dict[tuple[str, int], Future[list[Any]]] = {}
#: seconds for a name server to answer; later is a network error, and is tried again like one
RESOLVE_TIME = 5.0


async def look_up(host: str, port: int) -> list[Any]:
    """``getaddrinfo`` of the system. A caller that leaves does not stop it."""
    key = (host, port)
    found = _asked.get(key)
    if found is None:
        found = _asked[key] = _THREADS.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        found.add_done_callback(lambda _: _asked.pop(key, None))
    answer = asyncio.wrap_future(found)
    answer.add_done_callback(lambda f: f.cancelled() or f.exception())  # taken: there may be nobody left
    return await asyncio.shield(answer)


async def resolve_public(host: str, port: int) -> list[str]:
    try:
        async with asyncio.timeout(RESOLVE_TIME):
            infos = await look_up(host, port)
    except OSError as exc:  # TimeoutError is one
        raise Unresolved(f"{host} does not resolve") from exc
    # IPv4 first: containers often have no IPv6 route, and the DNS order is not a preference
    ips = sorted({str(info[4][0]) for info in infos}, key=lambda ip: (":" in ip, ip))
    if not ips or not all(is_public(ip) for ip in ips):
        raise BlockedAddress(f"{host} resolves to a non-public address")
    return ips


def split_https_url(url: str) -> tuple[str, int, str]:
    """(host, 443, normalised base URL) of an https URL on the standard port, without credentials,
    query or fragment."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https":
        raise BlockedAddress("only https addresses are allowed")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise BlockedAddress("the address must not carry credentials, a query or a fragment")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BlockedAddress("the address has no host")
    try:
        port = parts.port or 443
    except ValueError as exc:
        raise BlockedAddress("bad port") from exc
    if port != 443:
        raise BlockedAddress("only the standard https port 443 is allowed")
    netloc = f"[{host}]" if ":" in host else host
    return host, port, f"https://{netloc}{parts.path.rstrip('/')}"


async def check_public_url(url: str) -> str:
    """The normalised URL if it is https and every address of its host is public."""
    host, port, base = split_https_url(url)
    await resolve_public(host, port)
    return base


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - the httpcore interface
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            ips = await resolve_public(host, port)
        except Unresolved as exc:
            # a name server that failed for a moment is a network error like any other, and is tried again
            raise httpcore.ConnectError(str(exc)) from exc
        # every address was vetted above; try them in turn, connecting only to vetted addresses
        last: Exception | None = None
        for ip in ips:
            try:
                return await self._inner.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        raise last or httpcore.ConnectError(f"no address of {host}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - the httpcore interface
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddress("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """An httpx transport whose every connection goes only to a public address."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        pool = getattr(self, "_pool", None)
        if not isinstance(
            pool, httpcore.AsyncConnectionPool
        ):  # pragma: no cover - fail closed on httpx changes
            raise RuntimeError("httpx transport layout changed: the network guard cannot be installed")
        pool._network_backend = _GuardedBackend()


def guarded_transport(**kw: Any) -> httpx.AsyncBaseTransport:
    return GuardedTransport(**kw)
