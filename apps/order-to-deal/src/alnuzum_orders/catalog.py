"""A company's catalog as the matching sees it, read from its CRM.

What a CRM keeps natively (name, article, price, unit, category, stock) is taken as is. What CRMs have
no field for lives in the product's description, one line each:

    Категория: Крепёж            (Category: …)    when the CRM has no product sections
    Единица: уп                  (Unit: …)        the unit the price is for, when the CRM's list lacks it
    Синонимы: саморез 3,5x35; шуруп 3.5x35        (Aliases: …)   other names customers use
    Упаковка: уп = 100 шт; кор = 10 уп            (Pack: …)      what a pack, a box or a coil holds
"""

import asyncio
import re
import time
from array import array
from collections.abc import Iterable
from dataclasses import InitVar, dataclass, field
from decimal import Decimal
from itertools import islice
from sys import getsizeof
from weakref import WeakSet

from alnuzum_crm.base import CRM, cut
from alnuzum_crm.errors import CrmUnavailable, CrmValidationError
from alnuzum_crm.types import Product
from alnuzum_orders.text import norm, sku_key, unit_of, weight, words_of

MAX_ITEMS = 5000
#: Bitrix24 gives 50 products at a time whatever is asked for; twice that, for products left out by ``prefix``
MAX_PAGES = 2 * MAX_ITEMS // 50
#: how much of a description is looked at, and of one line of it: more is no list of synonyms
TEXT_LIMIT, LINE_LIMIT = 50_000, 8_000
MAX_PACKS = 20
#: words of all names of one product that are compared, a name of 16 and twenty synonyms of 9. A line is
#: looked up in at most this many places per product: with 5000 products of 200 words the longest line takes
#: 80 ms (2026-12, a laptop), an ordinary line in an ordinary catalog 4 ms. The words after them are not
#: compared, only counted into the weight of their name: such a product scores lower, never higher
MAX_WORDS = 200
#: what one catalog may take in memory, in bytes. 5000 products with four synonyms take 13 MiB, with twenty
#: synonyms 26 MiB; 5000 products with every text at its limit took 113 MiB. A heavier catalog is refused
MAX_WEIGHT = 32 * 2**20
#: what all catalogs in memory may take together: being read, in work and kept. The process has 512 MB, takes
#: some 160 at rest and up to 54 for one answer of a CRM. Above ``CROWDED_WEIGHT`` a catalog being read is
#: refused once it has passed ``FREE_WEIGHT`` (5000 ordinary products take 13), above ``MAX_ALIVE_WEIGHT`` any
#: is. Nobody waits
MAX_ALIVE_WEIGHT, CROWDED_WEIGHT, FREE_WEIGHT = 224 * 2**20, 160 * 2**20, 16 * 2**20
#: for a whole catalog: 5000 products of Bitrix24 are 100 pages and twice as many requests, two a second
READ_SECONDS = 300
#: ``code`` of the two refusals, for whoever tells a person about them
TOO_LARGE, BUSY = "catalog_too_large", "catalog_busy"
#: what one cache may keep; the process has two, of orders and of voice
MAX_KEPT_WEIGHT = 48 * 2**20
MAX_KEPT = 200
#: in ``Index.names``: more than one product has this name
SEVERAL = -1
#: bytes of one entry of a dict, and of one more word with its first name: the count comes out 1 to 35 %
#: above what tracemalloc sees
_ENTRY, _WORD = 60, 160
_KEYS = {
    "категория": "category", "category": "category",
    "единица": "unit", "unit": "unit",
    "синонимы": "synonyms", "aliases": "synonyms", "synonyms": "synonyms",
    "упаковка": "pack", "pack": "pack", "packs": "pack",
}  # fmt: skip
# «уп = 100 шт» is read from its "=" to both sides, a short piece each way: searched for in a whole text, an
# expression that starts anywhere takes four times as long for a text twice as long
_UNIT_BEFORE = re.compile(r"([^\s=;,]+)\s*$")
_PACK_AFTER = re.compile(r"\s*([0-9]+(?:[.,][0-9]+)?)\s*([^\s;,]+)")
_PIECE = 100


@dataclass(frozen=True, slots=True)
class CatalogItem:
    id: str
    name: str
    sku: str | None
    price: Decimal | None
    currency: str | None
    unit: str
    category: str | None
    stock: Decimal | None
    synonyms: tuple[str, ...] = ()
    #: how many base units one of a unit holds: {"шт": 0.01, "кор": 10} for a pack of 100 sold by the pack
    packs: dict[str, Decimal] = field(default_factory=dict)

    @property
    def phrases(self) -> tuple[str, ...]:
        return (self.name, *self.synonyms)


def parse_description(text: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "")[:TEXT_LIMIT].splitlines():
        name, _, value = line[:LINE_LIMIT].partition(":")
        name, value = name.lstrip(), value.strip()
        if value and 2 <= len(name) <= 20 and (key := _KEYS.get(norm(name))):
            out[key] = value
    return out


def _pack_specs(spec: str) -> list[tuple[str, str, str]]:
    """(unit, number, of unit) for every «уп = 100 шт» of the text."""
    found: list[tuple[str, str, str]] = []
    before, *rest = spec.split("=")
    for after in rest:
        unit, amount = _UNIT_BEFORE.search(before[-_PIECE:]), _PACK_AFTER.match(after[:_PIECE])
        before = after
        if unit and amount:
            found.append((unit.group(1), amount.group(1), amount.group(2)))
            before = after[amount.end() :]
            if len(found) == MAX_PACKS:
                break
    return found


def _packs(spec: str, base: str) -> dict[str, Decimal]:
    """«уп = 100 шт; кор = 10 уп» for an item sold by the pack -> {"шт": 1/100, "кор": 10}."""
    raw: dict[str, tuple[Decimal, str]] = {}
    for unit, number, of in _pack_specs(spec):
        u, o = unit_of(unit), unit_of(of)
        if u and o:
            raw[u] = (Decimal(number.replace(",", ".")), o)
    factors: dict[str, Decimal] = {base: Decimal(1)}
    for _ in range(3):  # chains like кор -> уп -> шт
        for u, (n, of) in raw.items():
            if of in factors and u not in factors:
                factors[u] = n * factors[of]
            elif u in factors and of not in factors and n:
                factors[of] = factors[u] / n
    factors.pop(base)
    return factors


def item_of(product: Product) -> CatalogItem:
    about = parse_description(product.description)
    unit = unit_of(about.get("unit")) or unit_of(product.unit) or "шт"
    synonyms = tuple(s.strip() for s in about.get("synonyms", "").split(";") if s.strip())
    return CatalogItem(
        id=product.id,
        name=product.name.strip(),
        sku=product.sku,
        price=product.price,
        currency=product.currency,
        unit=unit,
        category=product.category or cut(about.get("category")) or None,
        stock=product.stock,
        synonyms=tuple(s[:200] for s in synonyms[:20]),
        packs=_packs(about.get("pack", ""), unit),
    )


class Index:
    """What the matching asks of a catalog, worked out once for all lines of all orders: which names have a
    word, how much each name weighs, whose a whole name or an article is. ``weight`` is what the products and
    all of this take in memory, in bytes."""

    __slots__ = ("__weakref__", "full", "items", "names", "owner", "skus", "weight", "words")

    def __init__(self, items: Iterable[CatalogItem] = ()) -> None:
        self.items: list[CatalogItem] = []
        self.skus: dict[str, int] = {}
        #: a whole name -> the number of its product, or SEVERAL
        self.names: dict[str, int] = {}
        #: a word -> the numbers of the names that have it, in order; a product's names go one after another
        self.words: dict[str, array[int]] = {}
        #: a name -> the number of its product; the weight of all its words
        self.owner = array("I")
        self.full = array("f")
        self.weight = 0
        _ALIVE.add(self)
        for item in items:
            self.add(item)

    def add(self, item: CatalogItem) -> None:
        n, room = len(self.items), MAX_WORDS
        self.items.append(item)
        self.weight += _bytes_of(item)
        if len(key := sku_key(item.sku)) >= 4:
            self.skus[key] = n
            self.weight += getsizeof(key) + _ENTRY
        for phrase in item.phrases:
            text = norm(phrase)
            if text not in self.names:
                self.names[text] = n
                self.weight += getsizeof(text) + _ENTRY
            elif self.names[text] != n:
                self.names[text] = SEVERAL
            if not room or not (found := dict.fromkeys(words_of(text))):
                continue
            name = len(self.owner)
            self.owner.append(n)
            self.full.append(sum(map(weight, found)))
            for word in islice(found, room):
                if (having := self.words.get(word)) is None:
                    having = self.words[word] = array("I")
                    self.weight += getsizeof(word) + _WORD
                having.append(name)
            taken = min(len(found), room)
            room -= taken
            self.weight += 10 + 5 * taken  # numbers of four bytes, and the room arrays keep to grow


#: every index somebody holds, for orders and voice alike: it leaves by itself with the last of them
_ALIVE: WeakSet[Index] = WeakSet()


def _alive() -> int:
    return sum(index.weight for index in _ALIVE)


def _bytes_of(item: CatalogItem) -> int:
    own = (item, item.id, item.name, item.sku, item.price, item.currency, item.category, item.stock)
    held = (item.synonyms, *item.synonyms, item.packs, *item.packs, *item.packs.values())
    return sum(map(getsizeof, (*own, *held)))


@dataclass(frozen=True)
class Catalog:
    items: tuple[CatalogItem, ...]
    currency: str | None
    has_stock: bool
    # what the CRM would not give, for the user: "w_b24_catalog" (a Bitrix24 webhook without «catalog»),
    # "w_b24_no_catalog" (a portal without the methods of that module)
    warning: str | None = None
    indexed: InitVar[Index | None] = None
    index: Index = field(init=False, repr=False, compare=False)

    def __post_init__(self, indexed: Index | None) -> None:
        object.__setattr__(self, "index", Index(self.items) if indexed is None else indexed)

    def by_id(self, item_id: str) -> CatalogItem | None:
        return next((i for i in self.items if i.id == item_id), None)


async def read_catalog(crm: CRM, *, prefix: str | None = None) -> Catalog:
    """Every saleable product of the CRM (``prefix``: only articles starting with it, for the demo
    accounts that also hold test records). A catalog above ``MAX_WEIGHT`` is refused, never cut."""
    index = Index()

    def take(products: Iterable[Product]) -> None:
        for product in products:
            if prefix and not (product.sku or "").startswith(prefix):
                continue
            if product.name.strip() and len(index.items) < MAX_ITEMS:
                index.add(item_of(product))
                if index.weight > MAX_WEIGHT:
                    raise CrmValidationError(
                        f"the product catalog takes more than {MAX_WEIGHT // 2**20} MiB in memory",
                        crm=crm.kind.value,
                        code=TOO_LARGE,
                    )

    cursor: str | None = None
    try:
        async with asyncio.timeout(READ_SECONDS):
            for _ in range(MAX_PAGES):  # a CRM its owner runs may name a next page for ever
                if len(index.items) >= MAX_ITEMS:
                    break
                page = await crm.list_products(cursor=cursor, limit=200)
                await asyncio.to_thread(take, page.items)
                if _alive() > MAX_ALIVE_WEIGHT:  # what is only kept goes first, it can be read again
                    for cache in _CACHES:
                        cache.clear()
                room = MAX_ALIVE_WEIGHT if index.weight <= FREE_WEIGHT else CROWDED_WEIGHT
                if _alive() > room:
                    raise CrmValidationError("too many catalogs in memory", crm=crm.kind.value, code=BUSY)
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
    except TimeoutError:
        raise CrmUnavailable(f"no whole catalog in {READ_SECONDS} s", crm=crm.kind.value) from None
    items = tuple(index.items)
    currency = next((i.currency for i in items if i.currency), None)
    warning = "w_b24_catalog" if getattr(crm, "stock_denied", False) else None
    if warning and getattr(crm, "stock_lacked", False):
        warning = "w_b24_no_catalog"
    return Catalog(items, currency, any(i.stock is not None for i in items), warning, index)


class CatalogCache:
    """Catalogs read in the last ``ttl`` seconds, per connection: an order does not re-read 200 products.
    Together they weigh at most ``MAX_KEPT_WEIGHT``: the ones read first leave first."""

    def __init__(self, ttl: float = 600) -> None:
        self.ttl = ttl
        self._kept: dict[str, tuple[float, Catalog]] = {}
        _CACHES.add(self)

    @property
    def weight(self) -> int:
        return sum(kept.index.weight for _, kept in self._kept.values())

    def get(self, key: str) -> Catalog | None:
        hit = self._kept.get(key)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        return None

    def put(self, key: str, catalog: Catalog) -> None:
        now = time.monotonic()
        self._kept = {k: v for k, v in self._kept.items() if k != key and now - v[0] < self.ttl}
        self._kept[key] = (now, catalog)
        while len(self._kept) > MAX_KEPT or self.weight > MAX_KEPT_WEIGHT:
            self.drop(next(iter(self._kept)))

    def drop(self, key: str) -> None:
        self._kept.pop(key, None)

    def clear(self) -> None:
        self._kept.clear()


_CACHES: WeakSet[CatalogCache] = WeakSet()
