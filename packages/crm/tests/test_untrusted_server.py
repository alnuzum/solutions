"""A portal its owner runs is a stranger's server: where our requests may go, how much and how long it may
answer. Every connection here is a real one: a TLS server on 127.0.0.1 that the test reaches only by teaching
the guard that 127.0.0.1 is public, and name answers that come from the test."""

import asyncio
import contextlib
import gzip
import json
import socket
import ssl
import threading
import time
import tracemalloc
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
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
from alnuzum_crm.http import (
    ANSWER_TOO_LARGE,
    BAD_CERTIFICATE,
    MAX_ANSWER,
    MAX_MARKS,
    HttpCore,
    RateLimiter,
    RetryPolicy,
)
from alnuzum_crm.netguard import GuardedTransport, Unresolved, resolve_public
from alnuzum_crm.odoo import Odoo
from alnuzum_crm.types import CompanyIn

KEY = "whsecrettoken123456"
HOOK = f"https://b24.example.com/rest/1/{KEY}/"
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

    monkeypatch.setattr(netguard, "look_up", fake)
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


@pytest.mark.parametrize("headers", [{"content-encoding": "deflate"}, {"content-encoding": "gzip"}])
async def test_a_body_that_does_not_unpack_is_an_error_of_the_portal(headers: dict[str, str]) -> None:
    async with core_of(core(lambda: Once(b"not packed"), headers, max_bytes=1000)) as c:
        with pytest.raises(CrmUnavailable, match="BadEncoding"):
            await c.send("GET", "https://portal.example.com/")


async def test_json_nested_too_deep_is_an_answer_without_json() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"[" * 100_000))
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


# --- how much memory ---


def filled(unit: str, size: int) -> bytes:
    return ("[" + ",".join([unit] * (size // (len(unit) + 1))) + "]").encode()


def with_text(units: list[str], size: int = 4 * 1024 * 1024) -> bytes:
    """The units, and one string with an emoji for the rest of the size."""
    body = "".join(f"{unit}," for unit in units)
    return f'[{body}"😀{"a" * (size - len(body.encode()) - 10)}"]'.encode()


M = 149_000
SHAPES = {
    "lists, 16 MiB": filled("[]", 2**24),
    "objects, 16 MiB": filled("{}", 2**24),
    "objects with a list, 16 MiB": filled('{"a":[]}', 2**24),
    "lists, 4 MiB": filled("[]", 2**22 - 8),
    "a text with one emoji": with_text([]),
    "lists and a text": with_text(["[]"] * (M // 2)),
    "objects and a text": with_text(['{"a":{"b":{}}}'] * (M // 4)),
    "keys with an emoji and a text": with_text([f'{{"😀{i:x}":"😁{i:x}"}}' for i in range(M // 2)]),
}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("key", ["result", "error"])
async def test_no_answer_takes_more_than_64_mib(shape: str, key: str) -> None:
    """Read, told to the journal, looked at for a refused token and parsed: all of it, whatever the portal
    writes and wherever it puts it."""
    body = b'{"%s":' % key.encode() + SHAPES[shape] + b"}"
    if len(body) > 2**22 and len(SHAPES[shape]) <= 2**22:
        body = body.replace(b"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", b"", 1)
    told: list[RestRequest] = []
    transport = httpx.MockTransport(lambda r: httpx.Response(401, stream=Once(body)))
    async with Bitrix24(CLOUD, transport=transport, on_request=told.append) as crm:
        tracemalloc.start()
        with contextlib.suppress(CrmError):
            await crm.account()
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert peak < 64 * 2**20
    refused = len(SHAPES[shape]) > 2**22 or shape == "lists, 4 MiB"
    assert [r.error == "AnswerTooLarge" for r in told] == [refused]  # once: not asked again


def product_row(i: int) -> dict[str, Any]:
    """A row of ``crm.deal.productrows.get`` as a portal gives it (the cassette's keys)."""
    recorded = json.loads((Path(__file__).parent / "cassettes" / "bitrix24.json").read_text())
    calls = (
        recorded if isinstance(recorded, list) else next(v for v in recorded.values() if isinstance(v, list))
    )
    body = next(
        c["body"] for c in calls if "productrows.get" in c["url"] and "PRODUCT_DESCRIPTION" in c["body"]
    )
    row: dict[str, Any] = json.loads(body)["result"][0]
    return row | {"ID": str(i), "PRODUCT_NAME": f"Кабель ВВГнг(А)-LS 3х2,5 мм², бухта 100 м, арт. {i}"}


async def test_the_largest_lawful_page_passes() -> None:
    """50 deals of 60 products in one batch, the largest answer an adapter asks for."""
    row = product_row(1)
    found = {f"d{d}": [row | {"ID": str(d * 100 + i)} for i in range(60)] for d in range(1, 51)}
    page = json.dumps({"result": {"result": found, "result_error": []}}, ensure_ascii=False).encode()
    marks = sum(page.count(c) for c in (b"{", b"[", b","))
    assert len(page) * 1.4 < MAX_ANSWER and marks * 1.4 < MAX_MARKS
    transport = httpx.MockTransport(lambda r: httpx.Response(200, stream=Once(page)))
    async with Bitrix24(CLOUD, transport=transport, rate=1000) as crm:
        lines = await crm._lines_of([str(d) for d in range(1, 51)], [0])
    assert sum(map(len, lines.values())) == 3000


async def test_a_batch_too_large_is_asked_in_halves() -> None:
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys = json.loads(request.content)["cmd"]
        asked.append(len(keys))
        size = 100_000 * len(keys)
        rows = {k: [{"PRODUCT_NAME": "x" * size, "QUANTITY": 1, "PRICE": 2, "PRODUCT_ID": 3}] for k in keys}
        return httpx.Response(200, stream=Once(json.dumps({"result": {"result": rows}}).encode()))

    async with Bitrix24(CLOUD, transport=httpx.MockTransport(handler), rate=1000) as crm:
        lines = await crm._lines_of([str(d) for d in range(1, 11)], [0])
    assert asked == [10, 5, 5]
    assert len(lines) == 10 and all(len(x[0].name) == 500 for x in lines.values())


@pytest.mark.parametrize("rows", [0, 1])
async def test_a_portal_that_names_a_next_page_for_ever_is_left(rows: int) -> None:
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(1)
        return httpx.Response(
            200, json={"result": [{"ID": "1", "TITLE": "x"}] * rows, "next": len(asked) * 50}
        )

    async with Bitrix24(CLOUD, transport=httpx.MockTransport(handler), rate=100_000) as crm:
        assert await crm.find_company(CompanyIn("Acme")) is None
    assert len(asked) <= 102


async def test_full_pages_do_not_pile_up() -> None:
    """Each page is within the limits; what they leave in memory together is not."""
    asked: list[int] = []
    page = json.dumps({"result": [{"ID": "1", "TITLE": "😀" + "x" * 3_900_000}], "next": 50}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(1)
        return httpx.Response(200, stream=Once(page))

    async with Bitrix24(CLOUD, transport=httpx.MockTransport(handler), rate=1000) as crm:
        with pytest.raises(CrmUnavailable) as caught:
            await crm.find_company(CompanyIn("Acme"))
    assert caught.value.code == ANSWER_TOO_LARGE and len(asked) == 5


async def test_a_list_too_large_for_its_long_texts_comes_without_them() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        texts = {"DESCRIPTION": "x" * 100_000} if "DESCRIPTION" in body["select"] else {}
        rows = [{"ID": str(i), "SUBJECT": "s", "DEADLINE": None} | texts for i in range(50)]
        return httpx.Response(200, stream=Once(json.dumps({"result": rows}).encode()))

    async with Bitrix24(CLOUD, transport=httpx.MockTransport(handler), rate=1000) as crm:
        assert len(await crm.client_tasks(company_id="1")) == 50


def purchases_portal(asked: list[int], lines_of_a_deal: str, deals: int = 50) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("crm.deal.list.json"):
            row = '{"ID":"#","TITLE":"t","CLOSEDATE":"2026-12-01T10:00:00+03:00"}'
            rows = ",".join(row.replace("#", str(i)) for i in range(1, deals + 1))
            return httpx.Response(200, content=f'{{"result":[{rows}]}}')
        asked.append(len(body["cmd"]))
        found = ",".join(f'"{key}":[{lines_of_a_deal}]' for key in body["cmd"])
        return httpx.Response(200, stream=Once(f'{{"result":{{"result":{{{found}}}}}}}'.encode()))

    return httpx.MockTransport(handler)


async def test_products_of_deals_have_one_budget_with_all_the_halves() -> None:
    """Each deal alone within the limits, all of them together not: an error, never a part of the purchases."""
    asked: list[int] = []
    hostile = ",".join(["{}"] * 70_000)
    async with Bitrix24(CLOUD, transport=purchases_portal(asked, hostile), rate=1000) as crm:
        tracemalloc.start()
        with pytest.raises(CrmUnavailable) as caught:
            await crm.purchases(company_id="1", limit=300)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert caught.value.code == ANSWER_TOO_LARGE and peak < 128 * 2**20
    assert len(asked) < 12  # halves are not asked once the budget is spent


async def test_two_readings_of_one_adapter_do_not_share_a_budget() -> None:
    line = json.dumps(product_row(1), ensure_ascii=False)
    async with Bitrix24(CLOUD, transport=purchases_portal([], ",".join([line] * 60)), rate=1000) as crm:
        pages = await asyncio.gather(*(crm.purchases(company_id="1", limit=300) for _ in range(6)))
    assert [sum(len(x.lines) for x in p.items) for p in pages] == [3000] * 6


async def test_a_page_has_no_more_rows_than_a_page() -> None:
    async with Bitrix24(CLOUD, transport=purchases_portal([], "", deals=3000), rate=1000) as crm:
        assert len((await crm.recent_purchases()).items) == 50


async def test_an_odoo_gives_no_more_rows_than_asked_and_no_long_texts() -> None:
    row = {"id": 1, "name": "n" * 2000, "default_code": "s" * 2000, "list_price": 1.0, "uom_id": [1, "u" * 2000],
           "currency_id": [1, "c" * 2000], "categ_id": [1, "g" * 2000], "description_sale": False}  # fmt: skip

    def handler(request: httpx.Request) -> httpx.Response:
        call = json.loads(request.content)["params"]
        rows = (
            7
            if call["method"] == "authenticate"
            else []
            if "ir.model.fields" in call["args"]
            else [row] * 300
        )
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": rows})

    async with Odoo("https://odoo.example.com", "d", "u", "k", transport=httpx.MockTransport(handler)) as crm:
        items = (await crm.list_products(limit=200)).items
    assert len(items) == 200
    x = items[0]
    assert [len(t or "") for t in (x.name, x.sku, x.unit, x.currency, x.category)] == [500, 0, 500, 500, 500]


# --- how many answers there are is the server's word ---


def pipelines(count: int, rows: list[dict[str, Any]], asked: list[str]) -> httpx.MockTransport:
    listed = json.dumps({"result": {"categories": [{"id": i} for i in range(1, count + 1)]}}).encode()
    stages = json.dumps({"result": rows}).encode()

    def portal(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, content=listed if "category" in asked[-1] else stages)

    return httpx.MockTransport(portal)


async def test_stages_of_a_portal_with_pipelines_without_end_are_bounded() -> None:
    few = [{"ID": "1", "STATUS_ID": "NEW", "NAME": "New"}]
    asked: list[str] = []
    async with Bitrix24(HOOK, rate=10**6, transport=pipelines(70_000, few, asked)) as crm:
        assert len(await crm.stages()) == 100
    assert len(asked) == 101
    # and each of them with as many stages as an answer holds
    many = [{"ID": str(i), "STATUS_ID": f"C{i}:" + "N" * 200, "NAME": "n" * 300} for i in range(4500)]
    asked.clear()
    async with Bitrix24(HOOK, rate=10**6, transport=pipelines(70_000, many, asked)) as crm:
        with pytest.raises(CrmUnavailable) as err:
            await crm.stages()
    assert err.value.code == ANSWER_TOO_LARGE and len(asked) < 12


# --- names ---


async def test_silent_name_servers_do_not_hold_the_look_ups_of_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The system waits for a silent name server in a thread: in threads of the guard, one for a name."""
    release = threading.Event()
    asked: list[str] = []

    def system(host: str, port: int, *_a: Any, **_k: Any) -> list[Any]:
        asked.append(host)
        if host.startswith("silent"):
            release.wait(10)
            raise socket.gaierror(socket.EAI_AGAIN, "again")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))]

    monkeypatch.setattr(socket, "getaddrinfo", system)
    monkeypatch.setattr(netguard, "RESOLVE_TIME", 0.2)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(2))
    names = [f"silent{i}.example.com" for i in range(8)]
    try:
        for _ in range(3):  # a check tries again: the same name takes no second thread
            got = await asyncio.gather(*(resolve_public(n, 443) for n in names), return_exceptions=True)
            assert all(isinstance(x, Unresolved) for x in got)
        assert sorted(asked) == names
        async with asyncio.timeout(1):
            assert await resolve_public("acme.example.com", 443) == ["93.184.215.14"]
            await loop.getaddrinfo("other.example.com", 443)  # the database, the model, the token servers
    finally:
        release.set()


async def test_a_name_server_out_of_time_is_a_network_error_and_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = 0

    async def slow(host: str, port: int) -> list[Any]:
        nonlocal asked
        asked += 1
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(netguard, "look_up", slow)
    monkeypatch.setattr(netguard, "RESOLVE_TIME", 0.02)
    async with Bitrix24(HOOK, rate=1000, retry=RetryPolicy(max_retries=2, backoff=0.01)) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.account()
    assert asked == 3


# --- what a server may do to the request itself ---


@pytest.mark.parametrize("name", ["utf-8", "none", "UTF-8"])
async def test_an_encoding_that_packs_nothing_is_read_as_it_is(name: str) -> None:
    async with core_of(core(lambda: Once(b'{"a":1}'), {"content-encoding": name}, max_bytes=100)) as c:
        assert (await c.send("GET", "https://b24.example.com/")).json() == {"a": 1}


async def test_a_broken_record_of_tls_is_a_network_error() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC]")

    retry = RetryPolicy(max_retries=1, backoff=0.01)
    async with Bitrix24(HOOK, rate=1000, retry=retry, transport=httpx.MockTransport(broken)) as crm:
        with pytest.raises(CrmUnavailable, match="SSLError"):
            await crm.account()


def test_a_retry_after_in_other_digits_is_no_number() -> None:
    policy = RetryPolicy(backoff=0.5)
    assert policy.delay(1, "\xb2") == policy.delay(1, "٣") == policy.delay(1, None) == 0.5
    assert policy.delay(1, " 7 ") == 7


async def test_a_fault_while_reading_an_answer_leaves_its_class_in_the_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mistake of ours reads as a bad answer to the person; the log says what it was, and no value."""

    async def fault(*_a: Any, **_k: Any) -> Any:
        raise KeyError("secret value")

    monkeypatch.setattr(Bitrix24, "_result", fault)
    async with Bitrix24(HOOK) as crm:
        with pytest.raises(CrmError):
            await crm.users()
    assert [r.getMessage() for r in caplog.records] == ["bitrix24 users: KeyError"]
