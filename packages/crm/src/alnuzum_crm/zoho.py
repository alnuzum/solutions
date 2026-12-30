"""Zoho CRM (API v8) with OAuth tokens of any Zoho data centre.

What differs from other CRMs, checked live:
- accounts have no INN field; a custom field labelled INN/ИНН/TIN/STIR is used when it exists;
- the search index lags behind writes (a record created a second ago is not found for some
  seconds), so a miss falls back to ``upsert`` on the system duplicate-check field
  (``Account_Name``, ``Email``), which matches without regard to case and never duplicates;
- deals carry no product lines: lines go to a quote linked to the deal (``Quoted_Items``), each
  line needs a product, so a line without one creates it; the deal ``Amount`` is the sum;
- a missing record answers 204;
- an access token lives an hour and Zoho issues at most ten per ten minutes per refresh token.
"""

from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, ClassVar
from urllib.parse import quote

import httpx

from alnuzum_crm.base import (
    CRM,
    at_most_one,
    aware,
    catalog_lines,
    dec,
    digits,
    hits_in_order,
    in_period,
    lookup_keys,
    norm_name,
    positive,
    record_id,
    require_one,
    round_money,
    same_due,
    same_email,
    same_name,
    same_phone,
    same_text,
    search_text,
)
from alnuzum_crm.errors import (
    CrmAuthError,
    CrmError,
    CrmNotFound,
    CrmPermissionError,
    CrmRateLimited,
    CrmUnavailable,
    CrmValidationError,
)
from alnuzum_crm.http import HttpCore, RetryPolicy, shared_limiter
from alnuzum_crm.oauth import ZOHO_API_HOSTS, ZOHO_WEB_HOSTS, zoho_host
from alnuzum_crm.tokens import TokenSource
from alnuzum_crm.types import (
    AccountInfo,
    ClientTask,
    CompanyHit,
    CompanyIn,
    ContactIn,
    CreatedDeal,
    CrmKind,
    Deal,
    DealHit,
    DealIn,
    DealLine,
    DealStatus,
    DealUpdate,
    FileIn,
    Leftovers,
    Page,
    Product,
    ProductIn,
    Purchase,
    Ref,
    Stage,
    TaskIn,
    User,
)

INN_NAMES = frozenset({"inn", "инн", "tin", "stir", "tax id"})
SCOPES = (
    "ZohoCRM.modules.ALL,ZohoCRM.settings.fields.READ,ZohoCRM.settings.modules.READ,"
    "ZohoCRM.users.READ,ZohoCRM.org.READ"
)


def _criteria_value(value: str) -> str:
    """Zoho criteria need ( ) , escaped with a backslash."""
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").replace(",", "\\,")


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value)
    if len(text) == 10:
        return datetime.combine(date.fromisoformat(text), datetime.min.time(), UTC)
    return datetime.fromisoformat(text)


def _split_name(name: str) -> tuple[str | None, str]:
    parts = name.strip().rsplit(" ", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else (None, parts[0])


def _forecast(kind: str) -> DealStatus:
    return (
        DealStatus.WON
        if kind == "Closed Won"
        else DealStatus.LOST
        if kind == "Closed Lost"
        else DealStatus.OPEN
    )


#: quotes of one subject read whole to tell which one was lost
QUOTES = 20
DEAL_FIELDS = "id,Deal_Name,Stage,Amount,Account_Name,Contact_Name"


def _lookup_name(value: Any) -> str | None:
    return str(value["name"]) if isinstance(value, dict) and value.get("name") else None


def _lookup_id(value: Any) -> str | None:
    return str(value["id"]) if isinstance(value, dict) and value.get("id") else None


class ZohoCRM(CRM):
    kind: ClassVar[CrmKind] = CrmKind.ZOHO
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {"inn", "fractional_amount", "delete", "line_prices", "stock", "close_date"}
    )
    #: our units to the values of the standard Usage_Unit list
    UNITS: ClassVar[dict[str, str]] = {"шт": "Pieces", "уп": "Pack", "кор": "Box", "м": "M"}

    def __init__(
        self,
        api_domain: str,
        tokens: TokenSource,
        *,
        inn_field: str | None = None,
        rate: float = 10,
        retry: RetryPolicy | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_host = zoho_host(api_domain, ZOHO_API_HOSTS)
        self._tokens = tokens
        self._core = HttpCore(
            self.kind.value,
            limiter=shared_limiter(f"zoho:{self.api_host}:{id(tokens)}", rate),
            retry=retry,
            timeout=timeout,
            transport=transport,
            base_url=f"https://{self.api_host}/crm/v8",
        )
        self._inn_field = inn_field
        self._inn_checked = inn_field is not None
        self._stages: dict[str, str] | None = None

    async def account(self) -> AccountInfo:
        data = await self._request("GET", "/org")
        orgs = data.get("org") if isinstance(data, dict) else None
        org = orgs[0] if isinstance(orgs, list) and orgs and isinstance(orgs[0], dict) else {}
        web = f"https://{ZOHO_WEB_HOSTS.get(self.api_host, 'crm.zoho.com')}/crm"
        if org.get("domain_name"):  # the Developer Edition has none: its pages live under /crm itself
            web += f"/{org['domain_name']}"
        name = org.get("company_name") or org.get("domain_name") or ""
        return AccountInfo(str(org.get("id", "")), str(name), web)

    def deal_link(self, account: AccountInfo, deal_id: str) -> str:
        return f"{account.web}/tab/Potentials/{self._id(deal_id)}"

    def _id(self, value: str | None) -> str:
        return record_id(value, self.kind.value)

    async def aclose(self) -> None:
        await self._core.aclose()

    # --- transport ---

    async def _request(self, method: str, path: str, **kw: Any) -> Any:
        token = await self._tokens.token()
        refreshed = False
        while True:
            resp = await self._core.send(
                method,
                path,
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                # an upsert finds the record of the first request by its key
                once=method == "POST" and not path.endswith("/upsert"),
                **kw,
            )
            if (
                resp.status_code == 401
                and not refreshed
                and self._code(resp) in ("INVALID_TOKEN", "AUTHENTICATION_FAILURE")
            ):
                refreshed = True
                token = await self._tokens.refresh(token)
                continue
            return self._parse(resp)

    @staticmethod
    def _code(resp: httpx.Response) -> str:
        try:
            data = resp.json()
        except ValueError:
            return ""
        return str(data.get("code", "")) if isinstance(data, dict) else ""

    def _parse(self, resp: httpx.Response) -> Any:
        status, crm = resp.status_code, self.kind.value
        if status == 204:
            return None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if status < 400:
            self._record_errors(data)
            return data
        body = data if isinstance(data, dict) else {}
        code = str(body.get("code", ""))
        text = f"{code or status}: {body.get('message', resp.reason_phrase)}"[:400]
        if status == 401 and code == "OAUTH_SCOPE_MISMATCH":
            raise CrmPermissionError(text, crm=crm, status=status, code=code)
        if status == 401:
            raise CrmAuthError(text, crm=crm, status=status, code=code)
        if status == 403:
            raise CrmPermissionError(text, crm=crm, status=status, code=code)
        if status == 404:
            raise CrmNotFound(text, crm=crm, status=status, code=code)
        if status == 429:
            raise CrmRateLimited(text, crm=crm, status=status, code=code)
        if status >= 500:
            raise CrmUnavailable(text, crm=crm, status=status, code=code)
        raise CrmValidationError(text, crm=crm, status=status, code=code)

    def _record_errors(self, data: Any) -> None:
        """Bulk endpoints answer 200/201 and put a per-record error inside."""
        if not isinstance(data, dict):
            return
        for item in data.get("data") or []:
            if isinstance(item, dict) and item.get("status") == "error":
                detail = item.get("details") or {}
                field = detail.get("api_name") if isinstance(detail, dict) else None
                text = f"{item.get('code')}: {item.get('message')}" + (f" ({field})" if field else "")
                raise CrmValidationError(text[:400], crm=self.kind.value, code=str(item.get("code")))

    async def _create(
        self,
        module: str,
        record: dict[str, Any],
        fields: str,
        same: Callable[[dict[str, Any], datetime], bool],
        *,
        listed: str | None = None,
    ) -> str:
        """A record made once (``CRM._once``)."""

        async def make() -> str:
            data = await self._request("POST", f"/{module}", json={"data": [record]})
            return str(data["data"][0]["details"]["id"])

        async def look(since: datetime) -> str | None:
            made = await self._lately(listed or f"/{module}", fields, since, same)
            return made[0] if made else None

        return await self._once(make, look)

    async def _lately(
        self, path: str, fields: str, since: datetime, same: Callable[[dict[str, Any], datetime], bool]
    ) -> list[str]:
        """The records of a list made since a moment that are the ``same``: among the newest 200 of a
        module, or in a related list (``listed``). Lists do not lag behind a write as the search does."""
        params: dict[str, Any] = {"fields": f"id,Created_Time,{fields}", "per_page": 200}
        if path.count("/") == 1:
            params |= {"sort_by": "Created_Time", "sort_order": "desc"}
        rows = (await self._request("GET", path, params=params) or {}).get("data") or []
        return self._new(rows, since, lambda r: _dt(r.get("Created_Time")), lambda r: same(r, since))

    async def _upsert(self, module: str, record: dict[str, Any], key: str) -> Ref:
        data = await self._request(
            "POST", f"/{module}/upsert", json={"data": [record], "duplicate_check_fields": [key]}
        )
        item = data["data"][0]
        return Ref(str(item["details"]["id"]), item.get("action") == "insert")

    async def _search(self, module: str, query: str) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/{module}/search?{query}")
        return list((data or {}).get("data") or [])

    # --- settings ---

    async def _fields(self, module: str) -> list[dict[str, Any]]:
        data = await self._request("GET", "/settings/fields", params={"module": module})
        return list((data or {}).get("fields") or [])

    async def _inn(self) -> str | None:
        if not self._inn_checked:
            for f in await self._fields("Accounts"):
                labels = {norm_name(str(f.get("field_label", ""))), norm_name(str(f.get("api_name", "")))}
                if f.get("custom_field") and labels & INN_NAMES:
                    self._inn_field = str(f["api_name"])
                    break
            self._inn_checked = True
        return self._inn_field

    async def _stage_types(self) -> dict[str, str]:
        """Stage name → "Open" | "Closed Won" | "Closed Lost", in the order of the pipeline."""
        if self._stages is None:
            stages: dict[str, str] = {}
            for f in await self._fields("Deals"):
                if f.get("api_name") == "Stage":
                    for v in f.get("pick_list_values") or []:
                        stages[str(v.get("actual_value") or v.get("display_value"))] = str(
                            v.get("forecast_type", "Open")
                        )
            self._stages = stages
        return self._stages

    # --- companies and contacts ---

    async def find_company(self, company: CompanyIn) -> str | None:
        inn_field = await self._inn() if company.inn else None
        if company.inn and inn_field:
            crit = f"({inn_field}:equals:{_criteria_value(digits(company.inn))})"
            found = await self._search("Accounts", f"criteria={quote(crit)}")
            hits = [r for r in found if digits(str(r.get(inn_field) or "")) == digits(company.inn)]
            if hits:
                return str(min(hits, key=lambda r: int(r["id"]))["id"])
        crit = f"(Account_Name:equals:{_criteria_value(company.name)})"
        hits = [
            r
            for r in await self._search("Accounts", f"criteria={quote(crit)}")
            if same_name(str(r.get("Account_Name", "")), company.name)
            # a name match counts only when the company has no INN or the same one
            and (
                not company.inn
                or not inn_field
                or digits(str(r.get(inn_field) or "")) in ("", digits(company.inn))
            )
        ]
        return str(min(hits, key=lambda r: int(r["id"]))["id"]) if hits else None

    async def _company_record(self, company: CompanyIn) -> dict[str, Any]:
        record: dict[str, Any] = {"Account_Name": company.name}
        inn_field = await self._inn() if company.inn else None
        if company.inn and inn_field:
            record[inn_field] = digits(company.inn)
        if company.phone:
            record["Phone"] = company.phone
        return record

    async def create_company(self, company: CompanyIn) -> str:
        inn_field = await self._inn() if company.inn else None

        def same(row: dict[str, Any], _since: datetime) -> bool:
            inn = digits(str(row.get(inn_field) or "")) if inn_field else ""
            return same_name(str(row.get("Account_Name", "")), company.name) and (
                inn in ("", digits(company.inn))
            )

        fields = f"Account_Name,{inn_field}" if inn_field else "Account_Name"
        return await self._create("Accounts", await self._company_record(company), fields, same)

    async def _create_company_ref(self, company: CompanyIn) -> Ref:
        # a company written seconds ago is not searchable yet: upsert never duplicates it
        return await self._upsert("Accounts", await self._company_record(company), "Account_Name")

    async def find_companies(
        self,
        *,
        inn: str | None = None,
        domain: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        name: str | None = None,
        limit: int = 20,
    ) -> list[CompanyHit]:
        # the word search looks into every text field, the site and the INN included; a company written in
        # the last minutes is not in the index yet (live 09.11: 2 to 5 minutes). Accounts keep no e-mail
        # (asked, Zoho answers FIELD_TYPE_UNAVAILABLE): the domain of the mail is asked as a word
        inn_field = await self._inn()
        keys = lookup_keys(inn=inn, domain=domain, email=None, phone=phone, name=name)
        queries = [f"word={quote(keys[k])}" for k in ("inn", "domain", "name") if keys.get(k)]
        if keys.get("phone"):
            queries.append(f"phone={quote(keys['phone'])}")
        if email and not keys.get("domain") and "@" in email:
            queries.append(f"word={quote(email.rsplit('@', 1)[1])}")
        found: dict[str, dict[str, Any]] = {}
        for query in queries:
            for row in await self._search("Accounts", query):
                found.setdefault(str(row["id"]), row)
        return [
            CompanyHit(
                cid,
                str(row.get("Account_Name") or ""),
                inn=digits(str(row.get(inn_field) or "")) or None if inn_field else None,
                phones=tuple(str(row[k]) for k in ("Phone",) if row.get(k)),
                web=tuple(str(row[k]) for k in ("Website",) if row.get(k)),
            )
            for cid, row in list(found.items())[:limit]
        ]

    async def users(self) -> list[User]:
        data = await self._request("GET", "/users", params={"type": "ActiveUsers", "per_page": 200})
        return [
            User(str(u["id"]), str(u.get("full_name") or u.get("email") or u["id"]))
            for u in (data or {}).get("users") or []
        ]

    async def find_contact(self, contact: ContactIn) -> str | None:
        if contact.email:
            found = await self._search("Contacts", f"email={quote(contact.email.strip())}")
            hits = [r for r in found if same_email(r.get("Email"), contact.email)]
            if hits:
                return str(min(hits, key=lambda r: int(r["id"]))["id"])
        phone = digits(contact.phone)
        if len(phone) >= 7:
            hits = [
                r
                for r in await self._search("Contacts", f"phone={quote(phone)}")
                if same_phone(r.get("Phone"), phone) or same_phone(r.get("Mobile"), phone)
            ]
            if hits:
                return str(min(hits, key=lambda r: int(r["id"]))["id"])
        return None

    async def link_contact(self, contact_id: str, company_id: str) -> bool:
        data = await self._request(
            "GET", f"/Contacts/{self._id(contact_id)}", params={"fields": "Account_Name"}
        )
        if not data:
            raise CrmNotFound(f"contact {contact_id} not found", crm=self.kind.value, status=204)
        if (data["data"][0] or {}).get("Account_Name"):
            return False
        record = {"Account_Name": {"id": self._id(company_id)}}
        await self._request("PUT", f"/Contacts/{contact_id}", json={"data": [record]})
        return True

    @staticmethod
    def _contact_record(contact: ContactIn, company_id: str | None) -> dict[str, Any]:
        first, last = _split_name(contact.name)
        record: dict[str, Any] = {"Last_Name": last}
        if first:
            record["First_Name"] = first
        if contact.email:
            record["Email"] = contact.email.strip()
        if contact.phone:
            record["Phone"] = contact.phone
        if company_id:
            record["Account_Name"] = {"id": company_id}
        return record

    async def create_contact(self, contact: ContactIn, *, company_id: str | None = None) -> str:
        record = self._contact_record(contact, company_id)

        def same(row: dict[str, Any], _since: datetime) -> bool:
            return (
                all((row.get(k) or None) == record.get(k) for k in ("First_Name", "Last_Name"))
                and (not contact.email or same_email(row.get("Email"), contact.email))
                and (not contact.phone or same_phone(row.get("Phone"), contact.phone))
            )

        return await self._create("Contacts", record, "First_Name,Last_Name,Email,Phone", same)

    async def _create_contact_ref(self, contact: ContactIn, company_id: str | None) -> Ref:
        record = self._contact_record(contact, company_id)
        if contact.email:
            return await self._upsert("Contacts", record, "Email")
        return Ref(await self.create_contact(contact, company_id=company_id), True)

    # --- catalog ---

    async def create_product(self, product: ProductIn) -> str:
        record: dict[str, Any] = {"Product_Name": product.name, "Unit_Price": float(product.price)}
        if product.sku:
            record["Product_Code"] = product.sku
        if product.unit and product.unit in self.UNITS:
            record["Usage_Unit"] = self.UNITS[product.unit]
        if product.description:
            record["Description"] = product.description
        if product.stock is not None:
            record["Qty_in_Stock"] = float(product.stock)
        return await self._create(
            "Products",
            record,
            "Product_Name,Product_Code,Unit_Price",
            lambda r, _since: (
                same_name(str(r.get("Product_Name", "")), product.name)
                and dec(r.get("Unit_Price")) == product.price
                and (r.get("Product_Code") or None) == (product.sku or None)
            ),
        )

    async def list_products(
        self, *, query: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> Page[Product]:
        page = int(cursor or 1)
        fields = (
            "id,Product_Name,Product_Code,Unit_Price,Currency,"
            "Usage_Unit,Product_Category,Description,Qty_in_Stock"
        )
        per_page = min(limit, 200)
        if query:
            data = await self._request(
                "GET", f"/Products/search?word={quote(query)}&page={page}&per_page={per_page}"
            )
        else:
            data = await self._request(
                "GET", "/Products", params={"fields": fields, "page": page, "per_page": per_page}
            )
        rows = list((data or {}).get("data") or [])
        items = tuple(
            Product(
                id=str(r["id"]),
                name=str(r.get("Product_Name", "")),
                sku=r.get("Product_Code") or None,
                price=dec(r.get("Unit_Price")),
                currency=r.get("Currency") or None,
                unit=r.get("Usage_Unit") or None,
                category=r.get("Product_Category") or None,
                description=r.get("Description") or None,
                stock=dec(r.get("Qty_in_Stock")),
            )
            for r in rows
        )
        more = bool((data or {}).get("info", {}).get("more_records"))
        return Page(items, str(page + 1) if more else None)

    # --- deals ---

    async def create_deal(self, deal: DealIn) -> CreatedDeal:
        created: list[str] = []
        product_ids: list[str] = []
        for line in deal.lines:
            if line.product_id:
                product_ids.append(line.product_id)
            else:
                new = await self.create_product(ProductIn(line.name, line.unit_price, line.sku))
                created.append(new)
                product_ids.append(new)
        stages = await self._stage_types()
        if deal.stage_id and deal.stage_id not in stages:
            raise CrmValidationError(f"no stage {deal.stage_id!r} in Zoho", crm=self.kind.value)
        stage = deal.stage_id or next((s for s, t in stages.items() if t == "Open"), "Qualification")
        record: dict[str, Any] = {
            "Deal_Name": deal.title[:120],  # Zoho refuses a longer one (INVALID_DATA, live 09.11)
            "Stage": stage,
            "Amount": float(deal.amount),
            "Closing_Date": date.today().isoformat(),
        }
        if deal.company_id:
            record["Account_Name"] = {"id": deal.company_id}
        if deal.contact_id:
            record["Contact_Name"] = {"id": deal.contact_id}
        if deal.tags:
            record["Tag"] = [{"name": t} for t in deal.tags]
        if deal.currency:
            record["Currency"] = deal.currency
        if deal.responsible_id:
            record["Owner"] = {"id": record_id(deal.responsible_id, self.kind.value)}

        def same(row: dict[str, Any], _since: datetime) -> bool:
            return (
                str(row["id"]) not in self.taken
                and row.get("Deal_Name") == record["Deal_Name"]
                and dec(row.get("Amount")) == round_money(deal.amount)
                and _lookup_id(row.get("Account_Name")) == (deal.company_id or None)
                and _lookup_id(row.get("Contact_Name")) == (deal.contact_id or None)
            )

        deal_id = await self._create("Deals", record, "Deal_Name,Amount,Account_Name,Contact_Name", same)
        if deal.lines:
            items = [
                {
                    "Product_Name": {"id": pid},
                    "Quantity": float(line.quantity),
                    "List_Price": float(line.unit_price),
                    "Description": line.name,
                }
                for pid, line in zip(product_ids, deal.lines, strict=True)
            ]
            quote_rec: dict[str, Any] = {
                "Subject": deal.title[:120],
                "Deal_Name": {"id": deal_id},
                "Quoted_Items": items,
            }
            if deal.company_id:
                quote_rec["Account_Name"] = {"id": deal.company_id}
            if deal.contact_id:
                quote_rec["Contact_Name"] = {"id": deal.contact_id}
            await self._create_quote(deal_id, quote_rec)
        return CreatedDeal(deal_id, tuple(created))

    async def _create_quote(self, deal_id: str, record: dict[str, Any]) -> str:
        """A quote of a deal, made once. Two quotes of a deal may have one subject: the items are compared."""

        def items(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
            return sorted(
                (_lookup_id(x.get("Product_Name")) or "", dec(x.get("Quantity")), dec(x.get("List_Price")))
                for x in rows
            )

        async def make() -> str:
            data = await self._request("POST", "/Quotes", json={"data": [record]})
            return str(data["data"][0]["details"]["id"])

        async def look(since: datetime) -> str | None:
            quotes = await self._lately(
                f"/Deals/{self._id(deal_id)}/Quotes",
                "Subject",
                since,
                lambda r, _since: r.get("Subject") == record["Subject"],
            )
            for found in quotes[:QUOTES]:
                quote_row = (await self._request("GET", f"/Quotes/{self._id(found)}"))["data"][0]
                if items(quote_row.get("Quoted_Items") or []) == items(record["Quoted_Items"]):
                    return found
            return None

        return await self._once(make, look)

    def _deal(self, row: dict[str, Any], stages: dict[str, str], lines: tuple[DealLine, ...] = ()) -> Deal:
        status = _forecast(stages.get(str(row.get("Stage", "")), "Open"))
        return Deal(
            id=str(row["id"]),
            title=str(row.get("Deal_Name", "")),
            amount=dec(row.get("Amount")),
            currency=row.get("Currency") or None,
            status=status,
            created_at=_dt(row.get("Created_Time")),
            closed_at=_dt(row.get("Closing_Date")) if status is not DealStatus.OPEN else None,
            lines=lines,
            stage_id=str(row["Stage"]) if row.get("Stage") else None,
        )

    async def _quote_ids(self, deal_id: str) -> list[str]:
        data = await self._request("GET", f"/Deals/{self._id(deal_id)}/Quotes", params={"fields": "id"})
        return [str(r["id"]) for r in (data or {}).get("data") or []]

    async def get_deal(self, deal_id: str) -> Deal:
        data = await self._request("GET", f"/Deals/{self._id(deal_id)}")
        if not data:
            raise CrmNotFound(f"deal {deal_id} not found", crm=self.kind.value, status=204)
        lines: list[DealLine] = []
        for qid in await self._quote_ids(deal_id):
            quote_row = (await self._request("GET", f"/Quotes/{self._id(qid)}"))["data"][0]
            for item in quote_row.get("Quoted_Items") or []:
                product = item.get("Product_Name") or {}
                lines.append(
                    DealLine(
                        name=str(item.get("Description") or product.get("name", "")),
                        quantity=Decimal(str(item.get("Quantity", 0))),
                        unit_price=Decimal(str(item.get("List_Price", 0))),
                        product_id=str(product["id"]) if product.get("id") else None,
                    )
                )
        return self._deal(data["data"][0], await self._stage_types(), tuple(lines))

    async def deal_history(
        self, *, company_id: str | None = None, contact_id: str | None = None, limit: int = 200
    ) -> list[Deal]:
        require_one(company_id, contact_id, self.kind.value)
        path = (
            f"/Accounts/{self._id(company_id)}/Deals"
            if company_id
            else f"/Contacts/{self._id(contact_id)}/Deals"
        )
        fields = "id,Deal_Name,Amount,Stage,Closing_Date,Created_Time,Currency"
        stages, page = await self._stage_types(), 1
        rows: list[dict[str, Any]] = []
        while len(rows) < limit:
            data = await self._request("GET", path, params={"fields": fields, "page": page, "per_page": 200})
            rows += list((data or {}).get("data") or [])
            if not (data or {}).get("info", {}).get("more_records"):
                break
            page += 1
        deals = [self._deal(r, stages) for r in rows[:limit]]
        return sorted(
            deals, key=lambda d: (d.created_at or datetime.min.replace(tzinfo=UTC), d.id), reverse=True
        )

    # --- files, notes, tasks ---

    async def attach_file(self, deal_id: str, file: FileIn) -> str:
        path = f"/Deals/{self._id(deal_id)}/Attachments"

        async def make() -> str:
            data = await self._request(
                "POST", path, files={"file": (file.name, file.content, file.mime_type)}
            )
            return str(data["data"][0]["details"]["id"])

        async def look(since: datetime) -> str | None:
            made = await self._lately(
                path, "File_Name", since, lambda r, _since: r.get("File_Name") == file.name
            )
            return made[0] if made else None

        return await self._once(make, look)

    async def add_note(self, deal_id: str, text: str) -> str:
        record = {
            "Note_Content": text,
            "Parent_Id": {"module": {"api_name": "Deals"}, "id": self._id(deal_id)},
        }
        return await self._create(
            "Notes",
            record,
            "Note_Content",
            lambda r, _since: same_text(r.get("Note_Content"), text),
            listed=f"/Deals/{self._id(deal_id)}/Notes",
        )

    async def add_task(self, deal_id: str, task: TaskIn) -> str:
        record: dict[str, Any] = {
            "Subject": task.text[:250],
            "Description": task.text,
            "Due_Date": task.due.date().isoformat(),
            "What_Id": {"id": self._id(deal_id)},
            "$se_module": "Deals",
        }
        if task.responsible_id:
            record["Owner"] = {"id": task.responsible_id}
        return await self._create_task(f"/Deals/{self._id(deal_id)}", record, task)

    async def _create_task(self, owner: str, record: dict[str, Any], task: TaskIn) -> str:
        # Zoho keeps the day of a deadline alone
        due = datetime.combine(task.due.date(), datetime.min.time(), UTC)
        return await self._create(
            "Tasks",
            record,
            "Subject,Due_Date",
            lambda r, since: (
                same_text(r.get("Subject"), record["Subject"])
                and same_due(_dt(r.get("Due_Date")), due, since)
            ),
            listed=f"{owner}/Tasks",
        )

    # --- the voice of a manager: find a deal, move it, add products ---

    async def stages(self) -> list[Stage]:
        return [Stage(name, name, _forecast(kind)) for name, kind in (await self._stage_types()).items()]

    async def _related_deals(self, module: str, text: str, limit: int) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/{module}/search", params={"word": text, "per_page": 5})
        rows: list[dict[str, Any]] = []
        for owner in list((data or {}).get("data") or [])[:5]:
            got = await self._request(
                "GET",
                f"/{module}/{self._id(str(owner['id']))}/Deals",
                params={"fields": DEAL_FIELDS, "per_page": limit},
            )
            rows += list((got or {}).get("data") or [])
        return rows

    async def find_deals(self, query: str, *, limit: int = 8) -> list[DealHit]:
        text = search_text(query)
        if len(text) < 2:
            return []
        data = await self._request("GET", "/Deals/search", params={"word": text, "per_page": limit})
        stages = await self._stage_types()

        def hit(by: str, r: dict[str, Any]) -> DealHit:
            return DealHit(
                str(r["id"]),
                str(r.get("Deal_Name") or ""),
                _lookup_name(r.get("Account_Name")),
                _lookup_name(r.get("Contact_Name")),
                str(r["Stage"]) if r.get("Stage") else None,
                dec(r.get("Amount")),
                _forecast(stages.get(str(r.get("Stage", "")), "Open")),
                by,
            )

        return hits_in_order(
            [
                [hit("title", r) for r in (data or {}).get("data") or []],
                [hit("company", r) for r in await self._related_deals("Accounts", text, limit)],
                [hit("contact", r) for r in await self._related_deals("Contacts", text, limit)],
            ],
            limit,
        )

    async def update_deal(self, deal_id: str, update: DealUpdate) -> None:
        positive(update, self.kind.value)
        record: dict[str, Any] = {}
        if update.stage_id is not None:
            if update.stage_id not in await self._stage_types():
                raise CrmValidationError(f"no stage {update.stage_id!r} in Zoho", crm=self.kind.value)
            record["Stage"] = update.stage_id
        if update.amount is not None:
            record["Amount"] = float(update.amount)
        if update.close_date is not None:
            record["Closing_Date"] = update.close_date.isoformat()
        if record:
            await self._request("PUT", f"/Deals/{self._id(deal_id)}", json={"data": [record]})

    async def add_lines(self, deal_id: str, lines: tuple[DealLine, ...]) -> None:
        """Lines of a Zoho deal live in its quotes: the added ones come as a quote of their own, so the
        quotes the deal has stay as they are."""
        catalog_lines(lines, self.kind.value)
        data = await self._request(
            "GET", f"/Deals/{self._id(deal_id)}", params={"fields": "Deal_Name,Account_Name,Contact_Name"}
        )
        if not data:
            raise CrmNotFound(f"deal {deal_id} not found", crm=self.kind.value, status=204)
        row = data["data"][0]
        quote: dict[str, Any] = {
            "Subject": f"+ {row.get('Deal_Name') or deal_id}"[:120],
            "Deal_Name": {"id": self._id(deal_id)},
            "Quoted_Items": [
                {
                    "Product_Name": {"id": self._id(line.product_id)},
                    "Quantity": float(line.quantity),
                    "List_Price": float(line.unit_price),
                    "Description": line.name,
                }
                for line in lines
            ],
        }
        for key in ("Account_Name", "Contact_Name"):
            if isinstance(row.get(key), dict) and row[key].get("id"):
                quote[key] = {"id": self._id(str(row[key]["id"]))}
        await self._create_quote(deal_id, quote)

    # --- cleanup ---

    # --- win-back: purchases and tasks on a client ---

    async def purchases(
        self,
        *,
        company_id: str | None = None,
        contact_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        lines: bool = True,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[Purchase]:
        """Won deals are the stages of the "Closed Won" forecast. A client's come from its related list (no
        lag); the account's from the search, whose index lags minutes behind a write, since COQL needs a scope
        the connection does not ask for (checked live 10.11). Products sit only in a quote read one by one."""
        at_most_one(company_id, contact_id, self.kind.value)
        stages = await self._stage_types()
        won = [name for name, kind in stages.items() if kind == "Closed Won"]
        fields = "id,Deal_Name,Amount,Stage,Closing_Date,Created_Time,Currency,Account_Name,Contact_Name"
        rows: list[dict[str, Any]] = []
        next_cursor: str | None = None
        if company_id or contact_id:
            path = (
                f"/Accounts/{self._id(company_id)}/Deals"
                if company_id
                else f"/Contacts/{self._id(contact_id)}/Deals"
            )
            page = 1
            while True:
                data = await self._request(
                    "GET", path, params={"fields": fields, "page": page, "per_page": 200}
                )
                rows += list((data or {}).get("data") or [])
                if not (data or {}).get("info", {}).get("more_records") or page >= 50:
                    break
                page += 1
        elif won:
            terms = ["(" + "or".join(f"(Stage:equals:{_criteria_value(w)})" for w in won) + ")"]
            if since:
                terms.append(f"(Closing_Date:greater_equal:{aware(since).date().isoformat()})")
            if until:
                terms.append(f"(Closing_Date:less_equal:{aware(until).date().isoformat()})")
            page = int(cursor or 1)
            data = await self._request(
                "GET",
                "/Deals/search",
                params={
                    "criteria": "(" + "and".join(terms) + ")",
                    "fields": fields,
                    "page": page,
                    "per_page": max(1, min(limit, 200)),
                },
            )
            rows = list((data or {}).get("data") or [])
            if (data or {}).get("info", {}).get("more_records"):
                next_cursor = str(page + 1)
        rows = [
            r
            for r in rows
            if stages.get(str(r.get("Stage", ""))) == "Closed Won"
            and in_period(_dt(r.get("Closing_Date")), since, until)
        ]
        if company_id or contact_id:
            rows = sorted(rows, key=lambda r: (str(r.get("Closing_Date")), str(r["id"])), reverse=True)[
                :limit
            ]
        out: list[Purchase] = []
        for r in rows:
            account, contact = r.get("Account_Name"), r.get("Contact_Name")
            out.append(
                Purchase(
                    deal_id=str(r["id"]),
                    title=str(r.get("Deal_Name", "")),
                    closed_at=_dt(r.get("Closing_Date")) or datetime.min.replace(tzinfo=UTC),
                    amount=dec(r.get("Amount")),
                    currency=r.get("Currency") or None,
                    company_id=str(account["id"])
                    if isinstance(account, dict) and account.get("id")
                    else None,
                    contact_id=str(contact["id"])
                    if isinstance(contact, dict) and contact.get("id")
                    else None,
                    lines=await self._quoted_lines(str(r["id"])) if lines else (),
                )
            )
        return Page(tuple(out), next_cursor)

    async def _quoted_lines(self, deal_id: str) -> tuple[DealLine, ...]:
        """The items of a deal's quotes, as ``get_deal`` reads them."""
        lines: list[DealLine] = []
        for qid in await self._quote_ids(deal_id):
            quote_row = (await self._request("GET", f"/Quotes/{self._id(qid)}"))["data"][0]
            for item in quote_row.get("Quoted_Items") or []:
                product = item.get("Product_Name") or {}
                lines.append(
                    DealLine(
                        name=str(item.get("Description") or product.get("name", "")),
                        quantity=Decimal(str(item.get("Quantity", 0))),
                        unit_price=Decimal(str(item.get("List_Price", 0))),
                        product_id=str(product["id"]) if product.get("id") else None,
                    )
                )
        return tuple(lines)

    def _task_owner(self, company_id: str | None, contact_id: str | None) -> tuple[str, str]:
        require_one(company_id, contact_id, self.kind.value)
        return ("Accounts", self._id(company_id)) if company_id else ("Contacts", self._id(contact_id))

    async def add_client_task(
        self, task: TaskIn, *, company_id: str | None = None, contact_id: str | None = None
    ) -> str:
        """A task on an account is "What_Id" with its module, on a contact "Who_Id" (checked live 10.11)."""
        module, owner_id = self._task_owner(company_id, contact_id)
        record: dict[str, Any] = {
            "Subject": task.text[:250],
            "Description": task.text,
            "Due_Date": task.due.date().isoformat(),
        }
        if module == "Accounts":
            record |= {"What_Id": {"id": owner_id}, "$se_module": "Accounts"}
        else:
            record["Who_Id"] = {"id": owner_id}
        if task.responsible_id:
            record["Owner"] = {"id": record_id(task.responsible_id, self.kind.value)}
        return await self._create_task(f"/{module}/{owner_id}", record, task)

    async def client_tasks(
        self, *, company_id: str | None = None, contact_id: str | None = None
    ) -> list[ClientTask]:
        module, owner_id = self._task_owner(company_id, contact_id)
        data = await self._request(
            "GET",
            f"/{module}/{owner_id}/Tasks",
            params={"fields": "Subject,Status,Due_Date", "per_page": 200},
        )
        return [
            ClientTask(str(t["id"]), str(t.get("Subject") or ""), _dt(t.get("Due_Date")))
            for t in (data or {}).get("data") or []
            if t.get("Status") != "Completed"
        ]

    async def discard_task(self, task_id: str) -> None:
        await self._delete("Tasks", [task_id])

    async def client_names(self, ids: Iterable[str], *, contacts: bool = False) -> dict[str, str]:
        """Records by ``ids``, a hundred a request; the related list a purchase came from gives the ids."""
        module, field = ("Contacts", "Full_Name") if contacts else ("Accounts", "Account_Name")
        wanted = sorted({self._id(i) for i in ids})
        out: dict[str, str] = {}
        for n in range(0, len(wanted), 100):
            params = {"ids": ",".join(wanted[n : n + 100]), "fields": field}
            data = await self._request("GET", f"/{module}", params=params)
            out |= {
                str(r["id"]): str(r.get(field) or "")
                for r in (data or {}).get("data") or []
                if isinstance(r, dict) and r.get("id")
            }
        return out

    async def _delete(self, module: str, ids: list[str]) -> None:
        for i in range(0, len(ids), 100):
            batch = [self._id(x) for x in ids[i : i + 100]]
            await self._request("DELETE", f"/{module}", params={"ids": ",".join(batch)})

    async def discard(self, leftovers: Leftovers) -> None:
        quotes: list[str] = []
        for deal_id in leftovers.deal_ids:
            try:
                quotes += await self._quote_ids(deal_id)
            except CrmError:
                continue
        await self._delete("Quotes", quotes)
        await self._delete("Tasks", list(leftovers.task_ids))
        await self._delete("Deals", list(leftovers.deal_ids))
        await self._delete("Contacts", list(leftovers.contact_ids))
        await self._delete("Accounts", list(leftovers.company_ids))
        await self._delete("Products", list(leftovers.product_ids))
