"""Bitrix24 through our Market application: the same methods with OAuth tokens instead of a webhook, the token
server that proves a portal, and the portal names that pass before the server sends anything."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from alnuzum_crm.bitrix24 import Bitrix24, is_cloud, portal_account, portal_host
from alnuzum_crm.errors import CrmAuthError, CrmUnavailable
from alnuzum_crm.http import RetryPolicy
from alnuzum_crm.oauth import BITRIX24_OAUTH, Bitrix24Grant, bitrix24_refresh
from alnuzum_crm.tokens import MemoryOAuthToken, StaticToken, TokenSet
from alnuzum_crm.types import DealIn

NO_RETRY = RetryPolicy(max_retries=0)


def grant_json(**kw: object) -> dict[str, object]:
    return {
        "access_token": "AT-new",
        "refresh_token": "RT-new",
        "expires_in": 3600,
        "member_id": "a223c6b3710f85df22e9377d6c4f7553",
        "user_id": 67,
        "client_endpoint": "https://acme.bitrix24.kz/rest/",
        "server_endpoint": "https://oauth.bitrix24.tech/rest/",
        "scope": "crm,catalog,user_brief",
        "status": "F",
        **kw,
    }


@pytest.mark.parametrize("host", ["acme.bitrix24.kz", "ACME.bitrix24.uz.", "my-co.bitrix24.com.br"])
def test_cloud_portals_pass(host: str) -> None:
    assert portal_host(host) == host.lower().rstrip(".")


def test_a_self_hosted_portal_passes_and_is_not_a_cloud_one() -> None:
    assert portal_host("B24.Example.com.") == "b24.example.com"
    assert portal_host("битрикс.пример.рф") == "xn--90aoai2aid.xn--e1afmkfd.xn--p1ai"
    assert not is_cloud("b24.example.com") and not is_cloud("evilbitrix24.ru")
    assert not is_cloud("acme.bitrix24.kz.example.com")
    assert is_cloud("acme.bitrix24.kz")


@pytest.mark.parametrize(
    "host",
    [
        "acme\n.bitrix24.kz",
        "b24.example.com\r\nset-cookie: a=b",
        "b24.example.com 'unsafe-inline'",
        "b24.example.com; script-src *",
        "b24.example.com!x",
        "*.example.com",
        "b24.example.com:443",
        "https://b24.example.com",
        "пример.рф/x",
        "пример.рф:8443",
        "localhost",
        "b24.internal",
        "10.0.0.1",
        "::1",
        "bitrix24.kz",
        "a.b.bitrix24.kz",
        "127.0.0.1",
        "",
        "-a.bitrix24.ru",
    ],
)
def test_other_hosts_are_not_portals(host: str) -> None:
    with pytest.raises(ValueError, match="Bitrix24"):
        portal_host(host)
    with pytest.raises(ValueError, match="Bitrix24"):
        Bitrix24(portal=host, tokens=StaticToken("t", crm="bitrix24"))


def test_an_adapter_is_a_webhook_or_a_portal_with_tokens() -> None:
    with pytest.raises(ValueError, match="webhook address or a portal"):
        Bitrix24()
    with pytest.raises(ValueError, match="webhook address or a portal"):
        Bitrix24("https://acme.bitrix24.ru/rest/1/abcdef123456/", portal="acme.bitrix24.ru")
    with pytest.raises(ValueError, match="webhook address or a portal"):
        Bitrix24(portal="acme.bitrix24.ru")


async def test_the_token_goes_in_the_body_and_an_expired_one_is_refreshed_once() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        if body.get("auth") == "AT-old":
            return httpx.Response(
                401, json={"error": "expired_token", "error_description": "The access token expired"}
            )
        if request.url.path == "/rest/crm.deal.add.json":
            return httpx.Response(200, json={"result": 77})
        return httpx.Response(200, json={"result": "RUB"})

    refreshed: list[str] = []

    async def refresher(current: TokenSet) -> TokenSet:
        refreshed.append(current.refresh_token)
        return TokenSet("AT-fresh", "RT-fresh", datetime.now(UTC) + timedelta(hours=1))

    tokens = MemoryOAuthToken(TokenSet("AT-old", "RT-old", datetime.now(UTC) + timedelta(hours=1)), refresher)
    async with Bitrix24(
        portal="acme.bitrix24.kz", tokens=tokens, transport=httpx.MockTransport(handler), retry=NO_RETRY
    ) as crm:
        deal = await crm.create_deal(DealIn("Проба", currency="KZT"))
    assert deal.id == "77"
    assert refreshed == ["RT-old"]
    for request in seen:
        assert request.url.host == "acme.bitrix24.kz"
        assert "AT-" not in str(request.url)  # never in an address: addresses reach logs
    assert json.loads(seen[-1].content)["auth"] == "AT-fresh"


async def test_a_token_refused_again_after_the_refresh_is_an_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_token"})

    async def refresher(current: TokenSet) -> TokenSet:
        return TokenSet("AT-2", "RT-2", datetime.now(UTC) + timedelta(hours=1))

    tokens = MemoryOAuthToken(TokenSet("AT-1", "RT-1", datetime.now(UTC) + timedelta(hours=1)), refresher)
    async with Bitrix24(
        portal="acme.bitrix24.kz", tokens=tokens, transport=httpx.MockTransport(handler), retry=NO_RETRY
    ) as crm:
        with pytest.raises(CrmAuthError):
            await crm.account()


UNCHECKED = {"error": "CONNECTION_ERROR", "error_description": "Error connecting to authorization server"}


@pytest.mark.parametrize("silent", [1, 2, 9])
async def test_a_token_the_portal_could_not_check_is_not_a_refused_one(silent: int) -> None:
    """A self-hosted portal asks the token server about a token it has not seen; when it gets no answer, it says
    401 and runs nothing. The request goes again, a writing one too, and is never a lost access."""
    asked: list[str] = []

    def portal(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(401, json=UNCHECKED) if len(asked) <= silent else httpx.Response(200, json=OK)

    OK = {"result": 501}
    crm = Bitrix24(
        portal="b24.example.com",
        tokens=StaticToken("AT-1", crm="bitrix24"),
        rate=1000,
        retry=RetryPolicy(max_retries=4, backoff=0.0),
        transport=httpx.MockTransport(portal),
    )
    async with crm:
        if silent < 3:
            assert (await crm.call("crm.deal.add", {"fields": {}})) == OK
            assert len(asked) == silent + 1
            return
        with pytest.raises(CrmUnavailable) as caught:
            await crm.call("crm.deal.add", {"fields": {}})
    assert caught.value.code == "CONNECTION_ERROR" and len(asked) == 3


async def test_an_application_held_back_for_its_load_is_not_a_lost_access() -> None:
    held = {"error": "OVERLOAD_LIMIT", "error_description": "REST API is blocked due to overload."}
    async with Bitrix24(
        portal="b24.example.com",
        tokens=StaticToken("AT-1", crm="bitrix24"),
        retry=NO_RETRY,
        transport=httpx.MockTransport(lambda _: httpx.Response(401, json=held)),
    ) as crm:
        with pytest.raises(CrmUnavailable):
            await crm.account()


async def test_the_token_server_names_the_portal_and_the_user() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=grant_json())

    grant = await bitrix24_refresh("app.x", "secret-x", "RT-old", transport=httpx.MockTransport(handler))
    assert (grant.portal, grant.member_id, grant.user_id) == (
        "acme.bitrix24.kz",
        "a223c6b3710f85df22e9377d6c4f7553",
        "67",
    )
    assert grant.tokens.refresh_token == "RT-new"
    assert str(seen[0].url).startswith(BITRIX24_OAUTH)
    assert seen[0].url.params["grant_type"] == "refresh_token"
    assert "RT-new" not in repr(grant) and "AT-new" not in repr(grant)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, {"error": "wrong_client"}),  # what the server answers a foreign client (live, 29.11.2026)
        (400, {"error": "invalid_grant", "error_description": "Invalid refresh token"}),
        (200, grant_json(member_id="../x")),
        (200, grant_json(refresh_token="")),
        (200, "not json"),
    ],
)
async def test_what_does_not_prove_a_portal_is_refused(status: int, body: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    with pytest.raises(CrmAuthError) as caught:
        await bitrix24_refresh("app.x", "secret-x", "RT-old", transport=httpx.MockTransport(handler))
    assert "secret-x" not in str(caught.value) and "RT-old" not in str(caught.value)


async def named(endpoint: str) -> Bitrix24Grant:
    """A grant whose ``client_endpoint`` is this."""
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=grant_json(client_endpoint=endpoint)))
    return await bitrix24_refresh("app.x", "secret-x", "RT-old", transport=transport)


@pytest.mark.parametrize(
    "endpoint",
    [
        "",
        "https://b24.example.com/rest/",
        "https://B24.example.com:443/rest/",
        "https://evil.example.com/rest/",
        "http://b24.example.com/rest/",
        "https://b24.example.com:8443/rest/",
        "https://10.0.0.5/rest/",
        "https://[::1]/rest/",
        "https://b24.local/rest/",
        "https://bitrix/rest/",
        "https://u:p@b24.example.com/rest/",
        "https://b24.example.com:x/rest/",
        "//b24.example.com/rest/",
        "https://acme.bitrix24.kz/rest/",
    ],
)
async def test_the_address_the_token_server_names_for_a_self_hosted_portal_is_not_taken(
    endpoint: str,
) -> None:
    """Whoever sent the last request to such a portal decides what it is. The tokens have no address until the
    one their user opened the application at is given, and then no other."""
    grant = await named(endpoint)
    assert grant.portal is None or endpoint == "https://acme.bitrix24.kz/rest/"
    if grant.portal is None:
        with pytest.raises(ValueError, match="without its address"):
            _ = grant.account
        with pytest.raises(CrmAuthError):
            grant.at("acme.bitrix24.kz")  # not a cloud portal, whatever its frame says
    opened = grant.at("portal.example.com")
    assert opened.portal == "portal.example.com" and opened.tokens is grant.tokens
    assert opened.at("portal.example.com") is opened
    for other in ("evil.example.com", "acme.bitrix24.kz"):
        with pytest.raises(CrmAuthError):
            opened.at(other)


async def test_in_the_cloud_the_token_server_names_the_address() -> None:
    grant = await named("https://acme.bitrix24.kz/rest/")
    assert grant.portal == "acme.bitrix24.kz" and grant.at("acme.bitrix24.kz") is grant
    with pytest.raises(CrmAuthError):
        grant.at("other.bitrix24.kz")
    # its holder may show them at an address of their own: another portal, with nothing of this one
    assert grant.at("evil.example.com").account != grant.account


async def test_a_self_hosted_portal_is_kept_under_its_member_id_and_its_address() -> None:
    member = str(grant_json()["member_id"])
    cloud = await named("https://acme.bitrix24.kz/rest/")
    assert cloud.account == portal_account(member, "acme.bitrix24.kz") == member
    box = await named("https://b24.example.com/rest/")
    here, there = box.at("b24.example.com").account, box.at("evil.example.com").account
    assert here == portal_account(member, "b24.example.com") and here != there
    for kept in (here, there):  # fits the column, and is neither a member_id nor the host of a webhook
        assert len(kept) == 64 and kept.startswith("box:") and "." not in kept and member not in kept
    assert portal_account("a" * 32, "b24.example.com") != portal_account("b" * 32, "b24.example.com")


async def test_no_token_sends_nothing_and_a_dead_server_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(CrmAuthError):
        await bitrix24_refresh("app.x", "secret-x", "", transport=httpx.MockTransport(handler))
    with pytest.raises(CrmUnavailable):
        await bitrix24_refresh("app.x", "secret-x", "RT", transport=httpx.MockTransport(handler))

    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    with pytest.raises(CrmUnavailable):
        await bitrix24_refresh("app.x", "secret-x", "RT", transport=httpx.MockTransport(broken))
