"""A portal its owner runs is a stranger's server: where our requests may go, how much and how long it may
answer. Every connection here is a real one: a TLS server on 127.0.0.1 that the test reaches only by teaching
the guard that 127.0.0.1 is public, and name answers that come from the test."""

import asyncio
import gzip
import json
import socket
import ssl
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from alnuzum_crm import netguard
from alnuzum_crm.bitrix24 import Bitrix24, RestRequest
from alnuzum_crm.errors import CrmError, CrmUnavailable
from alnuzum_crm.http import BAD_CERTIFICATE, HttpCore, RateLimiter, RetryPolicy
from alnuzum_crm.netguard import GuardedTransport
from alnuzum_crm.odoo import Odoo
from alnuzum_crm.types import CompanyIn

KEY = "whsecrettoken123456"
CLOUD = f"https://acme.bitrix24.ru/rest/1/{KEY}/"
NO_RETRY = RetryPolicy(max_retries=0)


def answers(monkeypatch: pytest.MonkeyPatch, *ips: str) -> list[str]:
    """Every name resolves to the next address of ``ips`` (the last one repeats); "" is no such name."""
    asked: list[str] = []

    async def fake(host: Any, port: Any, *a: Any, **kw: Any) -> list[Any]:
        asked.append(str(host))
        ip = ips[min(len(asked), len(ips)) - 1]
        if not ip:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake)
    return asked


INTERNAL = [
    "127.0.0.1",
    "10.0.0.7",
    "172.18.0.2",
    "192.168.1.1",
    "169.254.169.254",
    "::1",
    "::ffff:169.254.169.254",
    "64:ff9b::a00:7",
    "fd00::7",
    "fe80::1",
]


@pytest.mark.parametrize("ip", INTERNAL)
async def test_no_request_of_the_adapter_reaches_a_non_public_address(
    monkeypatch: pytest.MonkeyPatch, ip: str
) -> None:
    """The cloud too: one rule for every portal."""
    asked = answers(monkeypatch, ip)
    told: list[RestRequest] = []
    async with Bitrix24(CLOUD, retry=NO_RETRY, timeout=2, on_request=told.append) as crm:
        with pytest.raises(CrmUnavailable) as caught:
            await crm.account()
    assert asked == ["acme.bitrix24.ru"]
    assert KEY not in str(caught.value) and ip not in str(caught.value) and "public" not in str(caught.value)
    assert told == []  # nothing was sent


async def test_a_name_that_fails_for_a_moment_is_tried_again_like_any_network_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = answers(monkeypatch, "", "", "10.0.0.7")
    quick = RetryPolicy(max_retries=2, backoff=0.01)
    async with Bitrix24(CLOUD, retry=quick, timeout=2) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.account()
    assert len(asked) == 3


# --- how much and how long ---


def core(stream: Callable[[], httpx.AsyncByteStream], headers: dict[str, str], **kw: Any) -> HttpCore:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, stream=stream())

    return HttpCore(
        "test", limiter=RateLimiter(1000), retry=RetryPolicy(max_retries=3, backoff=0.01),
        transport=httpx.MockTransport(handler), **kw,
    )  # fmt: skip


class Endless(httpx.AsyncByteStream):
    def __init__(self, piece: bytes, pause: float = 0.0) -> None:
        self.piece, self.pause, self.sent = piece, pause, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(self.pause)
            self.sent += len(self.piece)
            yield self.piece


class Once(httpx.AsyncByteStream):
    def __init__(self, body: bytes, step: int = 65536) -> None:
        self.body, self.step = body, step

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for i in range(0, len(self.body), self.step):
            yield self.body[i : i + self.step]


async def test_an_answer_without_end_is_cut_and_not_asked_again() -> None:
    made: list[Endless] = []

    def endless() -> Endless:
        made.append(Endless(b"x" * 65536))
        return made[-1]

    async with core_of(core(endless, {}, max_bytes=1_000_000)) as c:
        with pytest.raises(CrmUnavailable, match="AnswerTooLarge"):
            await c.send("GET", "https://portal.example.com/")
    assert len(made) == 1 and made[0].sent < 1_200_000


async def test_an_archive_that_unpacks_into_gigabytes_is_cut_while_it_unpacks() -> None:
    bomb = gzip.compress(b"\0" * 200_000_000)
    assert len(bomb) < 250_000
    async with core_of(core(lambda: Once(bomb), {"content-encoding": "gzip"}, max_bytes=1_000_000)) as c:
        import tracemalloc

        tracemalloc.start()
        with pytest.raises(CrmUnavailable, match="AnswerTooLarge"):
            await c.send("GET", "https://portal.example.com/")
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert peak < 8_000_000


async def test_a_byte_at_a_time_ends_with_the_time_of_the_request() -> None:
    started = time.monotonic()
    async with core_of(core(lambda: Endless(b" ", 0.02), {}, max_bytes=1_000_000, total=0.3)) as c:
        with pytest.raises(CrmUnavailable, match="TotalTimeout"):
            await c.send("GET", "https://portal.example.com/")
    assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    ("encoding", "packed"),
    [
        ("gzip", gzip.compress(b'{"result": "ok"}')),
        ("deflate", zlib.compress(b'{"result": "ok"}')),
        ("identity", b'{"result": "ok"}'),
    ],
)
async def test_an_ordinary_answer_is_unpacked_as_before(encoding: str, packed: bytes) -> None:
    async with core_of(core(lambda: Once(packed, 5), {"content-encoding": encoding}, max_bytes=1000)) as c:
        resp = await c.send("GET", "https://portal.example.com/")
    assert resp.json() == {"result": "ok"}


@pytest.mark.parametrize("headers", [{"content-encoding": "br"}, {"content-encoding": "gzip"}])
async def test_a_body_that_does_not_unpack_is_an_error_of_the_portal(headers: dict[str, str]) -> None:
    async with core_of(core(lambda: Once(b"not packed"), headers, max_bytes=1000)) as c:
        with pytest.raises(CrmUnavailable, match="BadEncoding"):
            await c.send("GET", "https://portal.example.com/")


async def test_json_nested_too_deep_is_an_answer_without_json() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"[" * 200_000))
    async with Bitrix24(CLOUD, retry=NO_RETRY, transport=transport) as crm:
        with pytest.raises(CrmError, match="without JSON"):
            await crm.account()


# --- a real connection ---


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A self-signed certificate of acme.bitrix24.ru and its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "acme.bitrix24.ru")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("acme.bitrix24.ru")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    at = tmp_path_factory.mktemp("tls")
    crt, pem = at / "portal.crt", at / "portal.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return crt, pem


@pytest.fixture
def self_signed(certificate: tuple[Path, Path]) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(*certificate)
    return context


@pytest.fixture
def trusting(certificate: tuple[Path, Path]) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(certificate[0]))


class core_of:
    def __init__(self, c: HttpCore) -> None:
        self.c = c

    async def __aenter__(self) -> HttpCore:
        return self.c

    async def __aexit__(self, *exc: object) -> None:
        await self.c.aclose()


@pytest.fixture
async def server(
    monkeypatch: pytest.MonkeyPatch, self_signed: ssl.SSLContext
) -> AsyncIterator[Callable[[Callable[[bytes], bytes]], Awaitable[int]]]:
    """A TLS server on 127.0.0.1 with a certificate of its own making; returns its port."""
    running: list[asyncio.Server] = []

    async def start(answer: Callable[[bytes], bytes]) -> int:
        async def talk(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            writer.write(answer(head))
            await writer.drain()
            writer.close()

        srv = await asyncio.start_server(talk, "127.0.0.1", 0, ssl=self_signed)
        running.append(srv)
        return int(srv.sockets[0].getsockname()[1])

    yield start
    for srv in running:
        srv.close()


def on_port(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    """127.0.0.1 counts as public and 443 means ``port``: the rest of the guard is as in service."""
    real = netguard.is_public
    monkeypatch.setattr(netguard, "is_public", lambda ip: ip == "127.0.0.1" or real(ip))
    answers(monkeypatch, "127.0.0.1")
    inner = netguard._GuardedBackend.connect_tcp

    async def connect(self: Any, **kw: Any) -> Any:
        return await inner(self, **{**kw, "port": port})

    monkeypatch.setattr(netguard._GuardedBackend, "connect_tcp", connect)


async def test_a_self_signed_certificate_is_refused_and_named(
    monkeypatch: pytest.MonkeyPatch, server: Callable[..., Awaitable[int]]
) -> None:
    heard: list[bytes] = []

    def answer(head: bytes) -> bytes:
        heard.append(head)
        return b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}"

    on_port(monkeypatch, await server(answer))
    async with Bitrix24(CLOUD, retry=RetryPolicy(max_retries=3, backoff=5), timeout=5) as crm:
        with pytest.raises(CrmUnavailable) as caught:
            await crm.account()
    assert caught.value.code == BAD_CERTIFICATE
    assert heard == [] and KEY not in str(caught.value)


async def test_a_redirect_inside_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, server: Callable[..., Awaitable[int]], trusting: ssl.SSLContext
) -> None:
    heard: list[bytes] = []

    def answer(head: bytes) -> bytes:
        heard.append(head)
        return b"HTTP/1.1 307 Go\r\nlocation: https://169.254.169.254/latest/\r\ncontent-length: 0\r\n\r\n"

    port = await server(answer)
    on_port(monkeypatch, port)
    asked = answers(monkeypatch, "127.0.0.1")
    async with Bitrix24(CLOUD, retry=NO_RETRY, timeout=5, transport=GuardedTransport(verify=trusting)) as crm:
        with pytest.raises(CrmError, match="redirect"):
            await crm.account()
    assert len(heard) == 1 and asked == ["acme.bitrix24.ru"]


async def test_the_address_is_looked_at_on_every_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name that led outside when it was checked and leads inside when we connect."""
    asked = answers(monkeypatch, "93.184.215.14", "169.254.169.254")
    assert await netguard.check_public_url("https://acme.bitrix24.ru") == "https://acme.bitrix24.ru"
    async with Bitrix24(CLOUD, retry=NO_RETRY, timeout=2) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.account()
    assert len(asked) == 2


async def test_an_odoo_is_bounded_the_same_way() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, stream=Endless(b" " * 1_000_000)))
    async with Odoo("https://odoo.example.com", "db", "user", "key", transport=transport) as crm:
        with pytest.raises(CrmUnavailable, match="AnswerTooLarge"):
            await crm.find_company(CompanyIn("x"))


def test_the_numbers_of_the_json_above_are_what_a_portal_sends() -> None:
    """A page of 50 products with 60 KB of description each passes."""
    page = json.dumps({"result": [{"ID": str(i), "DESCRIPTION": "д" * 30_000} for i in range(50)]})
    from alnuzum_crm.http import MAX_ANSWER

    assert len(page.encode()) * 1.5 < MAX_ANSWER
