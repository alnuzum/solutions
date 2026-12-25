"""A self-hosted portal may lack a method: an update is not installed or a module is off. The shapes of the
answers are those of a live one (rest 26.0.0)."""

import inspect
import json
import re
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from alnuzum_crm import bitrix24
from alnuzum_crm import errors as e
from alnuzum_crm.bitrix24 import LACKS, Bitrix24, RestRequest, lacked
from alnuzum_crm.http import RetryPolicy
from alnuzum_crm.testing import NO_METHOD
from alnuzum_crm.types import CompanyIn, DealIn, ProductIn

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


# --- what is read or written without a method ---

PRODUCT = {
    "ID": "7", "NAME": "Кабель", "PRICE": "10.00", "CURRENCY_ID": "RUB", "XML_ID": "SKU-7", "MEASURE": "5",
    "SECTION_ID": "3",
}  # fmt: skip


def _same(answer: Any, _params: dict[str, Any]) -> Any:
    return answer


def shop(**more: Any) -> Answers:
    answers: dict[str, Any] = {
        "crm.product.list": [PRODUCT],
        "crm.measure.list": [{"ID": "5", "SYMBOL_RUS": "м"}],
        "crm.productsection.list": [{"ID": "3", "NAME": "Кабели"}],
        "crm.product.add": 70,
        "crm.deal.add": 50,
        "crm.currency.base.get": "KZT",
        "crm.currency.list": [{"CURRENCY": "USD", "BASE": "N"}, {"CURRENCY": "UZS", "BASE": "Y"}],
    }
    return {m: partial(_same, got) for m, got in (answers | more).items()}


NO_STOCK = {"catalog.catalog.list", "catalog.product.list"}


@pytest.mark.parametrize(
    ("missing", "unit", "category"),
    [
        (set(), "м", "Кабели"),
        ({"crm.measure.list"}, None, "Кабели"),
        ({"crm.productsection.list"}, "м", None),
        ({"crm.measure.list", "crm.productsection.list"}, None, None),
    ],
)
async def test_products_are_read_without_units_or_categories(
    missing: set[str], unit: str | None, category: str | None
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    async with box(shop(), missing | NO_STOCK, calls) as crm:
        for _ in range(2):  # the second page of a catalog does not ask again
            (found,) = (await crm.list_products()).items
            assert (found.name, found.sku, found.unit, found.category) == ("Кабель", "SKU-7", unit, category)
        assert crm.stock_denied and crm.stock_lacked


async def test_a_product_is_made_without_what_the_portal_cannot_name() -> None:
    """Without the list of sections a new one could be the second of its name: none is made."""
    calls: list[tuple[str, dict[str, Any]]] = []
    async with box(shop(), {"crm.measure.list", "crm.productsection.list"}, calls) as crm:
        assert await crm.create_product(ProductIn("Кабель", Decimal(10), unit="м", category="Кабели")) == "70"
    ((_, made),) = [c for c in calls if c[0].endswith(".add")]
    assert made["fields"] == {"NAME": "Кабель", "PRICE": 10.0, "CURRENCY_ID": "KZT"}


@pytest.mark.parametrize(
    ("missing", "answers", "currency"),
    [
        (set(), {}, "KZT"),
        ({"crm.currency.base.get"}, {}, "UZS"),
        ({"crm.currency.base.get"}, {"crm.currency.list": [{"CURRENCY": "USD", "BASE": "N"}]}, None),
        ({"crm.currency.base.get"}, {"crm.currency.list": []}, None),
        ({"crm.currency.base.get", "crm.currency.list"}, {}, None),
    ],
)
async def test_the_currency_is_the_portals_or_left_to_it(
    missing: set[str], answers: dict[str, Any], currency: str | None
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    async with box(shop(**answers), missing, calls) as crm:
        for _ in range(2):
            await crm.create_deal(DealIn("d", total=Decimal(1)))
    made = [p["fields"] for m, p in calls if m == "crm.deal.add"]
    assert len(made) == 2 and all(f.get("CURRENCY_ID") == currency for f in made)
    assert currency is not None or not any("CURRENCY_ID" in f for f in made)
    assert sum(m.startswith("crm.currency.") for m, _ in calls) <= 1  # asked once


@pytest.mark.parametrize("method", ["crm.measure.list", "crm.productsection.list"])
async def test_a_portal_that_is_busy_is_not_one_without_the_method(method: str) -> None:
    def portal(request: httpx.Request) -> httpx.Response:
        if method in request.url.path:
            return httpx.Response(503, json={"error": "QUERY_LIMIT_EXCEEDED"})
        return httpx.Response(
            200, json={"result": shop()[request.url.path.rsplit("/", 1)[1].removesuffix(".json")]({})}
        )

    retry = RetryPolicy(max_retries=0)
    async with Bitrix24(HOOK, rate=1000, retry=retry, transport=httpx.MockTransport(portal)) as crm:
        with pytest.raises(e.CrmRateLimited):
            await crm.list_products()


# --- a batch: PHP writes an empty array as [] whatever it was to hold ---


@pytest.mark.parametrize("optional", [False, True])
async def test_a_batch_where_every_command_failed(optional: bool) -> None:
    """``result.result`` is ``[]`` then: the errors still belong to their commands."""
    asked: list[RestRequest] = []
    cmds: dict[str, tuple[str, dict[str, Any]]] = {
        "a": ("crm.requisite.list", {}),
        "b": ("crm.company.list", {}),
    }
    async with box({}, {"crm.requisite.list", "crm.company.list"}, on_request=asked.append) as crm:
        if optional:
            found = await crm._batch(cmds, optional=frozenset(cmds))
            assert {k: x.code for k, x in found.items()} == {
                "a": "lacks:crm.requisite.list",
                "b": "lacks:crm.company.list",
            }
        else:
            with pytest.raises(e.CrmUnsupported) as err:
                await crm._batch(cmds)
            assert err.value.code == "lacks:crm.requisite.list"
    assert [r.error for r in asked] == ["ERROR_METHOD_NOT_FOUND"]


async def test_a_batch_where_a_part_failed_keeps_the_rest() -> None:
    answers = shop(**{"crm.company.list": [], "crm.deal.list": [{"ID": "1"}]})
    asked: list[RestRequest] = []
    cmds: dict[str, tuple[str, dict[str, Any]]] = {
        "gone": ("user.get", {}),
        "none": ("crm.company.list", {}),
        "rows": ("crm.deal.list", {}),
    }
    async with box(answers, {"user.get"}, on_request=asked.append) as crm:
        found = await crm._batch(cmds, optional=frozenset({"gone"}))
        assert found["gone"].code == "lacks:user.get"
        assert (found["none"], found["rows"]) == ([], [{"ID": "1"}])
        with pytest.raises(e.CrmUnsupported):
            await crm._batch(cmds)
        del cmds["gone"]  # nothing failed: ``result_error`` is []
        assert await crm._batch(cmds) == {"none": [], "rows": [{"ID": "1"}]}
    assert [r.error for r in asked] == ["ERROR_METHOD_NOT_FOUND", "ERROR_METHOD_NOT_FOUND", None]


async def test_purchases_without_the_method_of_product_rows_are_an_error_not_empty_orders() -> None:
    """A reader that takes [] for "no products" would conclude wrongly about the client."""
    deal = {"ID": "1", "CLOSEDATE": "2026-10-01T03:00:00+03:00", "COMPANY_ID": "4", "OPPORTUNITY": "5.00"}
    async with box(shop(**{"crm.deal.list": [deal]}), {"crm.deal.productrows.get"}) as crm:
        assert len((await crm.purchases(lines=False)).items) == 1
        with pytest.raises(e.CrmUnsupported) as err:
            await crm.purchases()
    assert err.value.code == "lacks:crm.deal.productrows.get"


async def test_a_company_is_not_made_when_its_number_cannot_be_looked_for() -> None:
    """Every search of the batch failed: "not found" here would make a second company."""
    calls: list[tuple[str, dict[str, Any]]] = []
    answers = shop(**{"crm.company.list": [], "crm.company.add": 9})
    async with box(answers, {"crm.requisite.list"}, calls) as crm:
        with pytest.raises(e.CrmUnsupported) as err:
            await crm.find_or_create_company(CompanyIn("ООО Ромашка", inn="7707083893"))
    assert err.value.code == "lacks:crm.requisite.list" and calls == []
