"""A self-hosted portal may lack a method: an update is not installed or a module is off. The shapes of the
answers are those of a live one (rest 26.0.0)."""

import inspect
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from alnuzum_crm import bitrix24
from alnuzum_crm import errors as e
from alnuzum_crm.bitrix24 import LACKS, Bitrix24, RestRequest, lacked
from alnuzum_crm.http import RetryPolicy
from alnuzum_crm.testing import NO_METHOD

HOOK = "https://b24.example.com/rest/1/whsecrettoken123456/"
Answers = dict[str, Callable[[dict[str, Any]], Any]]


def box(
    answers: Answers, missing: set[str], calls: list[tuple[str, dict[str, Any]]] | None = None, **kw: Any
) -> Bitrix24:
    """An adapter to a portal in memory. PHP writes an empty array as ``[]`` whatever it was to hold: every
    part of the answer to a ``batch`` that is empty comes so."""

    def one(method: str, params: dict[str, Any]) -> Any:
        if calls is not None:
            calls.append((method, params))
        return answers[method](params)

    def portal(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1].removesuffix(".json")
        body = json.loads(request.content)
        if method in missing:
            return httpx.Response(404, json=NO_METHOD)
        if method != "batch":
            return httpx.Response(200, json={"result": one(method, body)})
        done: dict[str, Any] = {}
        failed: dict[str, Any] = {}
        for key, cmd in body["cmd"].items():
            name, _, query = cmd.partition("?")
            if name in missing:
                failed[key] = NO_METHOD
            else:
                done[key] = one(name, {k: v[0] for k, v in parse_qs(query).items()})
        parts: dict[str, Any] = {
            "result": done or [],
            "result_error": failed or [],
            "result_total": [],
            "result_next": [],
        }
        return httpx.Response(200, json={"result": parts | {"result_time": []}, "time": {}})

    retry = RetryPolicy(max_retries=0)
    return Bitrix24(HOOK, rate=1000, retry=retry, transport=httpx.MockTransport(portal), **kw)


async def test_a_missing_method_is_named_by_us_alone_and_in_a_batch() -> None:
    asked: list[RestRequest] = []
    async with box({}, {"crm.activity.todo.add"}, on_request=asked.append) as crm:
        with pytest.raises(e.CrmUnsupported) as alone:
            await crm.call("crm.activity.todo.add")
        with pytest.raises(e.CrmUnsupported) as inside:
            await crm._batch({"a": ("crm.activity.todo.add", {})})
    for err in (alone.value, inside.value):
        assert err.code == "lacks:crm.activity.todo.add"
        assert lacked(err.code) == ("crm.activity.todo.add", "crm")
    # the journal the Market asks for keeps the portal's own code beside the method
    assert [(r.method, r.status, r.error) for r in asked] == [
        ("crm.activity.todo.add", 404, "ERROR_METHOD_NOT_FOUND"),
        ("batch", 200, "ERROR_METHOD_NOT_FOUND"),
    ]


@pytest.mark.parametrize(
    ("answer", "error", "code"),
    [
        # the method is there, the key has no right to it: another error, its words stay
        (
            httpx.Response(401, json={"error": "insufficient_scope"}),
            e.CrmPermissionError,
            "insufficient_scope",
        ),
        # a portal cannot make us name a method: the word is ours
        (
            httpx.Response(404, json={"error": "ERROR_METHOD_NOT_FOUND", "error_description": "lacks:evil"}),
            e.CrmUnsupported,
            "lacks:crm.deal.add",
        ),
        (httpx.Response(400, json={"error": "lacks:crm.deal.add"}), e.CrmValidationError, "other"),
        (
            httpx.Response(404, json={"error": "NOT_FOUND", "error_description": "Not found"}),
            e.CrmNotFound,
            "NOT_FOUND",
        ),
    ],
)
async def test_only_the_portals_no_such_method_gives_the_code(
    answer: httpx.Response, error: type[e.CrmError], code: str
) -> None:
    retry = RetryPolicy(max_retries=0)
    async with Bitrix24(HOOK, retry=retry, transport=httpx.MockTransport(lambda r: answer)) as crm:
        with pytest.raises(error) as err:
            await crm.call("crm.deal.add")
    assert type(err.value) is error and err.value.code == code


@pytest.mark.parametrize(
    ("code", "module"),
    [
        ("lacks:crm.deal.add", "crm"),
        ("lacks:catalog.product.list", "catalog"),
        ("lacks:user.get", "rest"),
        ("lacks:batch", "rest"),
        ("ERROR_METHOD_NOT_FOUND", None),
        ("CrmUnsupported", None),
        ("lacks:", None),
        ("lacks:<b>", None),
        ("", None),
        (None, None),
    ],
)
def test_the_module_of_a_missing_method(code: str | None, module: str | None) -> None:
    found = lacked(code)
    assert (found.module if found else None) == module


def test_every_method_of_the_adapter_fits_where_codes_are_kept() -> None:
    """The solutions cut a code to 40 characters: a name cut short is a name of nothing."""
    names = set(re.findall(r'"((?:crm|catalog|user|app|event)\.[a-z.]+[a-z])"', inspect.getsource(bitrix24)))
    assert len(names) > 25
    assert not [n for n in names if len(LACKS + n) > 40]
