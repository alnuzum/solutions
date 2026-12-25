"""How many requests a note takes from a Bitrix24 portal, which lets about two a second through: a person
waits for the plan with a phone in hand."""

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from alnuzum_voice.engine import Result, analyze
from alnuzum_voice.model import VoiceReader

from alnuzum_crm import http
from alnuzum_crm.bitrix24 import Bitrix24
from alnuzum_crm.testing import Clock, MemoryPortal
from alnuzum_orders.catalog import read_catalog
from alnuzum_orders.demo_catalog import DEMO_CATALOG

from .conftest import API_KEY, FakeMessages, intent

HOOK = "https://example.bitrix24.ru/rest/1/WEBHOOKTOKEN/"
SAID = "По Навруз Строй, Дилшод Расулов, переведи на переговоры."
#: as the model names a deal: the company in both alphabets and the person
NAMES = ["Навруз Строй", "Navruz Stroy", "Дилшод Расулов"]


def demo_portal(*, delay: float = 0.0, products: int = 200) -> MemoryPortal:
    """The demo portal as a note reads it: ``products`` goods with their stock, one pipeline, a few deals."""
    goods = [
        {
            "ID": str(n),
            "NAME": item.name,
            "PRICE": str(item.price_rub),
            "CURRENCY_ID": "RUB",
            "XML_ID": f"{item.sku}-{n}",
            "MEASURE": "9",
            "SECTION_ID": "3",
            "DESCRIPTION": item.description(),
        }
        for n, item in ((n, DEMO_CATALOG[n % len(DEMO_CATALOG)]) for n in range(1, products + 1))
    ]
    deal = {"STAGE_SEMANTIC_ID": "P", "OPPORTUNITY": "0.00", "STAGE_ID": "NEW"}
    clients = [
        ("Ромашка", "Алишер", "Каримов"),
        ("Navruz Stroy", "Дилшод", "Расулов"),
        ("Бахор", "Анна", "Ли"),
    ]
    stages = [("NEW", "Новая", None), ("TALKS", "Переговоры", None), ("WON", "Сделка успешна", "S")]
    return MemoryPortal(
        {
            "crm.product.list": goods,
            "catalog.product.list": [{"id": int(g["ID"]), "iblockId": 14, "quantity": 5} for g in goods],
            "catalog.catalog.list": [{"iblockId": 14, "productIblockId": None}],
            "crm.measure.list": [{"ID": "9", "SYMBOL_RUS": "шт"}],
            "crm.productsection.list": [{"ID": "3", "NAME": "Электрика"}],
            "crm.category.list": [{"id": 0, "name": "Продажи"}],
            "crm.status.list": [
                {"ID": str(i), "ENTITY_ID": "DEAL_STAGE", "STATUS_ID": code, "NAME": name, "SEMANTICS": kind}
                for i, (code, name, kind) in enumerate(stages, 1)
            ],
            "crm.company.list": [{"ID": str(i), "TITLE": c} for i, (c, _, _) in enumerate(clients, 1)],
            "crm.contact.list": [
                {"ID": str(i), "NAME": name, "LAST_NAME": last}
                for i, (_, name, last) in enumerate(clients, 1)
            ],
            "crm.deal.list": [
                {
                    "ID": str(10 + i),
                    "TITLE": f"Демо · {company}: заказ",
                    "COMPANY_ID": str(i),
                    "CONTACT_ID": str(i),
                    **deal,
                }
                for i, (company, _, _) in enumerate(clients, 1)
            ],
        },
        delay=delay,
    )


async def free(_kind: str, _worst: Decimal, _seconds: int = 0) -> Callable[..., Awaitable[None]]:
    async def done(*_a: Any) -> None:
        return None

    return done


async def note(
    crm: Bitrix24, catalog: Any, names: list[str], thinks: Callable[[], None] = lambda: None
) -> Result:
    reader = VoiceReader(API_KEY)
    said = intent(deal={"queries": names, "phrases": [1]}, stage={"id": "TALKS", "phrases": [1]})

    def answer(_request: Any) -> Any:
        thinks()
        return said

    messages = FakeMessages([answer])
    reader._client = SimpleNamespace(beta=SimpleNamespace(messages=messages))  # type: ignore[assignment]
    return await analyze(
        phrases=[SAID], language="rus", source="voice", crm=crm, catalog=catalog, reader=reader, gate=free,
        demo=True,
    )  # fmt: skip


async def test_a_note_takes_a_few_requests_from_the_portal() -> None:
    portal = demo_portal()
    async with Bitrix24(HOOK, rate=1000, transport=portal) as crm:
        catalog = await read_catalog(crm)
        assert len(catalog.items) == 200 and catalog.has_stock
        assert len(portal.asked) <= 5  # products, units, sections, which catalog, stock
        portal.asked.clear()
        result = await note(crm, catalog, NAMES)
        assert result.deal_id == "12" and result.deal and result.deal["contact"] == "Дилшод Расулов"
        # the stages, the searches of four spellings, the deals of who was found, their names
        assert len(portal.asked) <= 2 + 4, portal.asked
        portal.asked.clear()
        # nobody has the whole name: its words are looked for too, all at once
        assert (await note(crm, catalog, ["Дилшот Расулов"])).deal_id == "12"
        assert len(portal.asked) <= 2 + 4, portal.asked


async def test_a_note_is_planned_in_seconds_at_the_rate_of_the_portal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer takes 0.11 s, as measured on production on 25.12.2026, the speech 1 s and the model 3 s. The
    goal is 10 s from a note to its plan with the catalog to read and 7 s without it."""
    clock = Clock()
    monkeypatch.setattr(http, "time", clock)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    portal = demo_portal(delay=0.11)

    def thinks() -> None:
        clock.now += 3

    catalog, took = None, []
    async with Bitrix24("https://speed.bitrix24.ru/rest/1/WEBHOOKTOKEN/", transport=portal) as crm:
        for _ in range(4):
            start = clock.now
            clock.now += 1
            catalog = catalog or await read_catalog(crm)
            assert (await note(crm, catalog, NAMES, thinks)).deal_id == "12"
            took.append(round(clock.now - start, 1))
    assert took[0] <= 6 and max(took[1:]) <= 5, took  # one note right after another
