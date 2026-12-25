"""What the Bitrix24 adapter tells ``on_request``: every request to the portal's REST, and nothing of what was in
it."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from alnuzum_crm.bitrix24 import Bitrix24, RestRequest
from alnuzum_crm.errors import CrmAuthError, CrmError, CrmUnavailable, CrmValidationError
from alnuzum_crm.http import RetryPolicy
from alnuzum_crm.tokens import MemoryOAuthToken, TokenSet
from alnuzum_crm.types import CompanyIn

KEY = "whsecrettoken123456"
WEBHOOK = f"https://acme.bitrix24.ru/rest/1/{KEY}/"
Answer = Callable[[httpx.Request], httpx.Response]


def adapter(answer: Answer, seen: list[RestRequest], retries: int = 0) -> Bitrix24:
    return Bitrix24(
        WEBHOOK,
        rate=1000,
        retry=RetryPolicy(max_retries=retries, backoff=0.0),
        transport=httpx.MockTransport(answer),
        on_request=seen.append,
    )


def outline(seen: list[RestRequest]) -> list[tuple[str, int | None, str | None]]:
    return [(r.method, r.status, r.error) for r in seen]


async def test_every_request_is_told_with_its_outline() -> None:
    seen: list[RestRequest] = []
    async with adapter(lambda r: httpx.Response(200, json={"result": []}), seen) as crm:
        await crm.call("crm.deal.list", {"filter": {"TITLE": "Ромашка"}})
    (row,) = seen
    assert (row.portal, row.method, row.status, row.error) == ("acme.bitrix24.ru", "crm.deal.list", 200, None)
    assert row.nested == {} and row.ms >= 0
    assert timedelta(0) <= datetime.now(UTC) - row.at < timedelta(minutes=1)


async def test_a_batch_names_its_methods_and_the_first_failure_inside() -> None:
    seen: list[RestRequest] = []
    # settings/how-to-call-rest-api/batch.md, "Пример ошибки (halt = 0)"
    refused = {"error": "insufficient_scope", "error_description": "of Ромашка"}
    answers = iter(
        [{"result": [], "result_error": {"b": refused}}, {"result": {"a": [], "b": []}, "result_error": []}]
    )
    async with adapter(lambda r: httpx.Response(200, json={"result": next(answers)}), seen) as crm:
        cmds: dict[str, tuple[str, dict[str, Any]]] = {
            "a": ("crm.company.list", {"filter": {"%TITLE": "Ромашка"}}),
            "b": ("crm.requisite.list", {"filter": {"RQ_INN": "305123456"}}),
            "c": ("crm.requisite.list", {}),
        }
        with pytest.raises(CrmError):
            await crm._batch(cmds)
        await crm._batch(cmds)
    assert outline(seen) == [("batch", 200, "insufficient_scope"), ("batch", 200, None)]
    assert seen[0].nested == {"crm.company.list": 1, "crm.requisite.list": 2}


async def test_a_repeat_a_broken_network_and_an_answer_without_json_are_told() -> None:
    seen: list[RestRequest] = []
    # _includes/system-errors.md: 503 QUERY_LIMIT_EXCEEDED
    busy = httpx.Response(503, json={"error": "QUERY_LIMIT_EXCEEDED", "error_description": "Too many"})
    answers: list[Any] = [
        busy,
        httpx.ConnectTimeout("to https://acme"),
        httpx.Response(200, json={"result": 1}),
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        got = answers.pop(0)
        if isinstance(got, Exception):
            raise got
        return got  # type: ignore[no-any-return]

    async with adapter(answer, seen, retries=2) as crm:
        await crm.call("crm.deal.add")
        answers += [httpx.Response(502, text="<html>bad gateway</html>")] * 3
        with pytest.raises(CrmUnavailable):
            await crm.call("crm.deal.get")
    assert outline(seen) == [
        ("crm.deal.add", 503, "QUERY_LIMIT_EXCEEDED"),
        ("crm.deal.add", None, "ConnectTimeout"),
        ("crm.deal.add", 200, None),
        *[("crm.deal.get", 502, "no_json")] * 3,
    ]


async def test_a_request_the_caller_stopped_waiting_for_is_told() -> None:
    seen: list[RestRequest] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError

    crm = Bitrix24(WEBHOOK, rate=1000, transport=httpx.MockTransport(slow), on_request=seen.append)
    async with crm:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(crm.call("crm.deal.list"), 0.05)
    assert outline(seen) == [("crm.deal.list", None, "Cancelled")]


async def test_the_call_repeated_with_a_fresh_token_is_two_requests() -> None:
    seen: list[RestRequest] = []

    async def refresher(tokens: TokenSet) -> TokenSet:
        return TokenSet("AT-fresh", "RT-2", datetime.now(UTC) + timedelta(hours=1))

    def answer(request: httpx.Request) -> httpx.Response:
        if b"AT-stale" in request.content:
            return httpx.Response(
                401, json={"error": "expired_token", "error_description": "AT-stale expired"}
            )
        return httpx.Response(200, json={"result": True})

    tokens = TokenSet("AT-stale", "RT-1", datetime.now(UTC) + timedelta(hours=1))
    async with Bitrix24(
        portal="acme.bitrix24.kz",
        tokens=MemoryOAuthToken(tokens, refresher),
        rate=1000,
        transport=httpx.MockTransport(answer),
        on_request=seen.append,
    ) as crm:
        await crm.call("app.info")
    assert outline(seen) == [("app.info", 401, "expired_token"), ("app.info", 200, None)]
    assert "AT-" not in repr(seen) and "RT-" not in repr(seen)


async def test_the_old_token_quoted_after_a_refresh_is_not_told() -> None:
    seen: list[RestRequest] = []
    stale, fresh = "0123456789abcdefstale", "0123456789abcdeffresh"

    async def refresher(tokens: TokenSet) -> TokenSet:
        return TokenSet(fresh, "RT-2", datetime.now(UTC) + timedelta(hours=1))

    def answer(request: httpx.Request) -> httpx.Response:
        first = stale.encode() in request.content
        return httpx.Response(
            401 if first else 400, json={"error": "expired_token" if first else f"E_{stale}"}
        )

    crm = Bitrix24(
        portal="acme.bitrix24.kz",
        tokens=MemoryOAuthToken(TokenSet(stale, "RT-1", datetime.now(UTC) + timedelta(hours=1)), refresher),
        rate=1000,
        transport=httpx.MockTransport(answer),
        on_request=seen.append,
    )
    async with crm:
        with pytest.raises(CrmValidationError):
            await crm.call("app.info")
    assert outline(seen) == [("app.info", 401, "expired_token"), ("app.info", 400, "other")]


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"error": "ERROR_CORE", "error_description": "ИНН 305123456 of Ромашка"}, "ERROR_CORE"),
        ({"error": 100, "error_description": "Unknown field"}, "100"),
        ({"error": "", "error_description": "Access denied."}, "empty"),
        # not codes: words, a tax number, a phone, the key of the webhook itself
        ({"error": "Ромашка is not a company"}, "other"),
        ({"error": "305123456"}, "other"),
        ({"error": "998712001101"}, "other"),
        ({"error": KEY}, "other"),
        ({"error": f"ERROR_{KEY}"}, "other"),
        ({"error": {"text": KEY}}, "other"),
        ({"message": "Ромашка"}, "other"),
    ],
)
async def test_only_a_code_of_an_error_is_told(body: dict[str, Any], code: str) -> None:
    seen: list[RestRequest] = []
    async with adapter(lambda r: httpx.Response(400, json=body), seen) as crm:
        with pytest.raises((CrmValidationError, CrmAuthError)):
            await crm.create_company(CompanyIn("Ромашка", inn="305123456", phone="998712001101"))
    assert outline(seen) == [("crm.company.add", 400, code)]
    for value in (KEY, "Ромашка", "305123456", "998712001101", "/rest/"):
        assert value not in repr(seen)


async def test_a_journal_that_fails_does_not_break_the_call() -> None:
    def broken(row: RestRequest) -> None:
        raise RuntimeError("the journal is down")

    crm = Bitrix24(
        WEBHOOK,
        rate=1000,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"result": 7})),
        on_request=broken,
    )
    async with crm:
        assert (await crm.call("crm.deal.add"))["result"] == 7
