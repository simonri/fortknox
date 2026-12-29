"""Port of src/app/api/webshop-orders/__tests__/list-and-settings.test.ts (36 with its each rows), through the routes. The
TS asserted the PostgREST filters; here the rows they select are read back, and the settings and chart that were stored."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, storno_service
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.tests.salary.conftest import as_viewer, refuse
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import country_rule_settings, endpoints
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARKED = datetime(2026, 8, 1, tzinfo=UTC)
LINES = (("1930", 500, 0), ("3001", 0, 500))
SETTINGS = "/webshop-orders/settings"
SHOP = "minbutik.myshopify.com"


async def break_reads(session: AsyncSession, table: str, column: str) -> None:
  """Every statement naming `column` fails: Accounted's queued read error."""
  await session.execute(text(f"ALTER TABLE {table} RENAME COLUMN {column} TO {column}_gone"))


class Orders:
  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.client, self.session, self.company, self.user, self.period = client, session, company, user, period

  async def add(self, number: str, **overrides: Any) -> UUID:
    return await insert_order(self.session, self.company, self.user, order_number=number, **overrides)

  async def entry(self, **columns: Any) -> UUID:
    return (await insert_entry(self.session, self.company, self.user.id, self.period, LINES, **{"source_type": "webshop_order", **columns}))[0]

  async def reversible(self) -> UUID:
    """A verifikat whose number is clear of the series' counter, which the fixture leaves at zero for the storno."""
    for account in ("1930", "3001"):
      await insert_account(self.session, self.company, self.user.id, account)
    return await self.entry(voucher_number=50)

  async def released(self) -> UUID:
    """A verifikat a plain storno reversed."""
    entry = await self.reversible()
    await engine.reverse_entry(self.session, self.company, self.user.id, str(entry))
    return entry

  async def list(self, query: str = "") -> dict[str, Any]:
    response = await self.client.get(f"/webshop-orders{query}")
    assert response.status_code == 200, response.text
    return response.json()

  async def numbers(self, query: str) -> set[str]:
    return {r["order_number"] for r in (await self.list(query))["data"]}


@pytest_asyncio.fixture
async def orders(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> Orders:
  return Orders(client, session, company, user, await insert_period(session, company, user.id))


class TestList:
  async def test_401_when_not_authenticated(self, app: FastAPI, orders: Orders) -> None:
    assert (await anonymous(app, "GET", "/webshop-orders")).status_code == 401

  async def test_400_on_an_invalid_filter_value(self, orders: Orders) -> None:
    assert (await orders.client.get("/webshop-orders?paid=maybe")).status_code == 400

  async def test_lists_rows_with_the_store_facet(self, orders: Orders) -> None:
    for number in ("1", "2", "3"):
      await orders.add(number)
    await orders.add("4", platform="shopify", store_scope="b.se", store_label="B", is_paid=False, paid_date=None)
    other = await insert_company(orders.session, orders.user.id)
    await insert_order(orders.session, other, orders.user, store_scope="other.se")
    body = await orders.list("?paid=paid&booked=unbooked&limit=2")
    assert (len(body["data"]), body["count"]) == (2, 3)
    # The facet lists every store of the company, one entry each, whatever the filter.
    assert body["stores"] == [
      {"platform": "shopify", "store_scope": "b.se", "store_label": "B"},
      {"platform": "woocommerce", "store_scope": "butik.example.se", "store_label": "Butiken"},
    ]
    row = body["data"][0]
    assert (row["total"], row["order_date"], row["booking_released"], row["vat_breakdown"]) == (
      500,
      "2026-08-01",
      False,
      [{"rate": 25, "net": 400, "tax": 100}],
    )

  async def test_newest_first_with_filters_and_pages(self, orders: Orders) -> None:
    for day in range(1, 5):
      await orders.add(str(day), order_date=datetime(2026, 7, day, tzinfo=UTC).date(), status="refunded" if day == 2 else "processing")
    await orders.add("refund", row_type="refund", total=-500, total_tax=-100, total_sek=-500)
    await orders.add("shopify", platform="shopify", store_scope=SHOP)
    assert [r["order_number"] for r in (await orders.list("?row_type=order&platform=woocommerce&limit=2&offset=1"))["data"]] == ["3", "2"]
    assert await orders.numbers("?status=refunded") == {"2"}
    assert await orders.numbers(f"?store_scope={SHOP}") == {"shopify"}
    assert await orders.numbers("?row_type=refund") == {"refund"}
    assert await orders.numbers("?paid=unpaid") == set()

  async def test_the_store_facet_never_stops_at_a_page_of_orders(self, orders: Orders) -> None:
    # accounted#17: a store whose orders all sit past the first 1,000 rows never reached the dropdown.
    first = await orders.add("a", store_scope="a.se", store_label="A")
    await orders.session.execute(
      text("""
        INSERT INTO webshop_orders (company_id, user_id, platform, store_scope, store_label, row_type, external_id, platform_order_id, order_number, status,
                                    is_paid, order_date, currency, total, total_tax)
        SELECT company_id, user_id, platform, store_scope, store_label, row_type, 'bulk_' || n, n::text, n::text, status, is_paid, order_date, currency, total,
               total_tax
          FROM webshop_orders, generate_series(1, 1499) n WHERE id = :id
      """),
      {"id": first},
    )
    await orders.add("b", store_scope="b.se", store_label="B")
    body = await orders.list()
    assert (body["count"], len(body["data"])) == (1501, 50)
    assert [s["store_scope"] for s in body["stores"]] == ["a.se", "b.se"]

  async def test_500_when_a_read_fails(self, orders: Orders, monkeypatch: pytest.MonkeyPatch) -> None:
    async def facet(*_args: Any) -> Any:
      raise RuntimeError("facet boom")

    monkeypatch.setattr(endpoints, "list_webshop_stores", facet)
    assert (await orders.client.get("/webshop-orders")).status_code == 500
    await break_reads(orders.session, "webshop_orders", "order_date")
    for query in ("", "?booked=unbooked"):
      response = await orders.client.get(f"/webshop-orders{query}")
      assert (response.status_code, response.json()["error"]["code"]) == (500, "INTERNAL_ERROR")

  async def test_500_when_the_released_verifikat_cannot_be_read(self, orders: Orders) -> None:
    await orders.add("1", journal_entry_id=await orders.entry())
    await break_reads(orders.session, "journal_entries", "voucher_series")
    for query in ("", "?booked=booked"):
      assert (await orders.client.get(f"/webshop-orders{query}")).status_code == 500

  async def test_a_manual_mark_is_booked_and_a_void_is_neither(self, orders: Orders) -> None:
    await orders.add("open")
    await orders.add("booked", journal_entry_id=await orders.entry())
    await orders.add("marked", manually_booked_at=MARKED)
    await orders.add("voided", manually_booked_at=MARKED, manually_voided=True, status="cancelled")
    assert await orders.numbers("?booked=unbooked") == {"open"}
    assert await orders.numbers("?booked=booked") == {"booked", "marked"}


class TestReleasedOrder:
  """An order a storno released from its verifikat."""

  async def test_lists_it_as_unbooked_and_keeps_it_out_of_the_booked_rows(self, orders: Orders) -> None:
    await orders.add("released", journal_entry_id=await orders.released())
    await orders.add("standing", journal_entry_id=await orders.entry())
    unbooked = await orders.list("?booked=unbooked")
    assert [(r["order_number"], r["booking_released"]) for r in unbooked["data"]] == [("released", True)]
    booked = await orders.list("?booked=booked")
    assert [(r["order_number"], r["booking_released"]) for r in booked["data"]] == [("standing", False)]

  async def test_marks_the_row_on_an_unfiltered_page(self, orders: Orders) -> None:
    await orders.add("released", journal_entry_id=await orders.released())
    await orders.add("standing", journal_entry_id=await orders.entry())
    await orders.add("open")
    body = await orders.list()
    assert {r["order_number"]: r["booking_released"] for r in body["data"]} == {"released": True, "standing": False, "open": False}

  async def test_a_reversed_verifikat_with_a_rattelse_reads_as_booked(self, orders: Orders) -> None:
    entry = await orders.reversible()
    lines = [{"account_number": "1930", "debit_amount": 400, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 400}]
    await storno_service.correct_entry(orders.session, orders.company, orders.user.id, str(entry), lines)
    await orders.add("corrected", journal_entry_id=entry)
    assert [r["booking_released"] for r in (await orders.list())["data"]] == [False]
    assert await orders.numbers("?booked=booked") == {"corrected"}


def accounts_rule(country: str, vat_rate: float | None, revenue_account: str, vat_account: str | None) -> dict[str, Any]:
  return {"country": country, "vat_rate": vat_rate, "mode": "accounts", "revenue_account": revenue_account, "vat_account": vat_account}


def swedish_rule(country: str, revenue_account: str) -> dict[str, Any]:
  return {"country": country, "vat_rate": None, "mode": "swedish", "revenue_account": revenue_account}


EXPORT = accounts_rule("NON_EU", 0, "3105", None)
OSS_RULES = [accounts_rule("EU", None, "3106", "2670"), EXPORT]
GERMANY = [accounts_rule("DE", None, "3013", "2674")]
SWISH = {"swish": {"mode": "book", "account": "1930"}}


class Settings:
  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    self.client, self.session, self.company, self.user = client, session, company, user

  async def put(self, **body: Any) -> httpx.Response:
    return await self.client.put(SETTINGS, json={"platform": "shopify", "store_scope": SHOP, **body})

  async def save(self, **body: Any) -> dict[str, Any]:
    response = await self.put(**body)
    assert response.status_code == 200, response.text
    return response.json()["data"]

  async def refused(self, rules: list[dict[str, Any]], **body: Any) -> list[dict[str, Any]]:
    """The problems of a refused rule set; nothing is stored."""
    response = await self.put(country_account_rules=rules, **body)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "WEBSHOP_COUNTRY_RULES_INVALID")
    assert await self.stored() == []
    return response.json()["error"]["details"]["problems"]

  async def stored(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM webshop_store_settings WHERE company_id = :c"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def account(self, number: str, name: str = "Konto", **columns: Any) -> None:
    await insert_account(self.session, self.company, self.user.id, number, account_name=name, **columns)

  async def chart(self) -> dict[str, tuple[str | None, float | None]]:
    """The VAT code and momssats of every account."""
    rows = await self.session.execute(
      text("SELECT account_number, default_vat_treatment, default_vat_rate FROM chart_of_accounts WHERE company_id = :c"), {"c": self.company}
    )
    return {r.account_number: (r.default_vat_treatment, None if r.default_vat_rate is None else float(r.default_vat_rate)) for r in rows}

  async def preset_chart(self, treatment: str | None = "reverse_charge_eu_goods", rate: float | None = 0) -> None:
    await self.account("3106", "Försäljning varor till annat EU-land, momspliktig", default_vat_treatment=treatment, default_vat_rate=rate)
    await self.account("2670", "Utgående moms på försäljning inom EU, OSS")
    await self.account("3105", "Försäljning varor till land utanför EU")


@pytest_asyncio.fixture
async def settings(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> Settings:
  return Settings(client, session, company, user)


class TestSettings:
  async def test_401_when_not_authenticated(self, app: FastAPI, settings: Settings) -> None:
    assert (await anonymous(app, "GET", SETTINGS)).status_code == 401
    body = {"platform": "woocommerce", "store_scope": "a.se", "payment_method_account_map": {}}
    assert (await anonymous(app, "PUT", SETTINGS, json=body)).status_code == 401

  async def test_403_for_viewers_who_still_read(self, settings: Settings) -> None:
    await as_viewer(settings.session, settings.company, settings.user)
    assert (await settings.put(payment_method_account_map={})).status_code == 403
    assert (await settings.client.get(SETTINGS)).status_code == 200

  async def test_get_returns_the_stored_mappings(self, settings: Settings) -> None:
    await settings.save(platform="woocommerce", store_scope="a.se", payment_method_account_map=SWISH)
    await settings.save(payment_method_account_map={})
    for query, scopes in (("", {"a.se", SHOP}), ("?platform=woocommerce", {"a.se"}), (f"?store_scope={SHOP}", {SHOP}), ("?platform=zettle", set())):
      response = await settings.client.get(f"{SETTINGS}{query}")
      assert response.status_code == 200
      assert {row["store_scope"] for row in response.json()["data"]} == scopes
    [row] = (await settings.client.get(f"{SETTINGS}?platform=woocommerce")).json()["data"]
    assert row["payment_method_account_map"] == SWISH

  async def test_a_failed_read_or_write_is_a_500(self, settings: Settings) -> None:
    await refuse(settings.session, "webshop_store_settings")
    assert (await settings.put(payment_method_account_map={})).status_code == 500
    await break_reads(settings.session, "webshop_store_settings", "store_scope")
    assert (await settings.client.get(f"{SETTINGS}?store_scope={SHOP}")).status_code == 500

  async def test_put_rejects_an_invalid_account_number(self, settings: Settings) -> None:
    response = await settings.put(payment_method_account_map={"swish": {"mode": "book", "account": "not-an-account"}})
    assert response.status_code == 400

  async def test_put_upserts_on_company_platform_and_store(self, settings: Settings) -> None:
    store = {"platform": "woocommerce", "store_scope": "a.se"}
    await settings.save(**store, payment_method_account_map=SWISH)
    mapping = {**SWISH, "bacs": {"mode": "invoice"}}
    saved = await settings.save(**store, payment_method_account_map=mapping)
    [row] = await settings.stored()
    assert (row["company_id"], row["user_id"], row["payment_method_account_map"]) == (settings.company, settings.user.id, mapping)
    assert saved["payment_method_account_map"] == mapping
    assert saved["id"] == str(row["id"])


class TestCountryRules:
  """country_account_rules (crm#1032)."""

  async def test_stores_the_oss_preset_and_adds_the_accounts_the_chart_lacks(self, settings: Settings) -> None:
    await settings.save(payment_method_account_map=SWISH)
    saved = await settings.save(country_account_rules=OSS_RULES)
    assert saved["country_account_rules"] == OSS_RULES
    # Only the part the request carries.
    assert saved["payment_method_account_map"] == SWISH
    # 3305: the services account an order with nothing to ship books instead of 3105 (#88).
    assert await settings.chart() == {"2670": (None, None), "3105": (None, None), "3106": ("oss", None), "3305": (None, None)}

  async def test_marks_an_existing_oss_sales_account_without_a_vat_code(self, settings: Settings) -> None:
    await settings.account("3013", "Försäljning OSS Tyskland")
    await settings.account("2674", "Utgående moms OSS Tyskland")
    await settings.save(country_account_rules=GERMANY)
    assert await settings.chart() == {"3013": ("oss", None), "2674": (None, None)}

  async def test_the_rules_are_stored_when_that_mark_fails(self, settings: Settings) -> None:
    await settings.account("3013", "Försäljning OSS Tyskland")
    await settings.account("2674", "Utgående moms OSS Tyskland")
    await refuse(settings.session, "chart_of_accounts")
    assert (await settings.save(country_account_rules=GERMANY))["country_account_rules"] == GERMANY
    assert (await settings.chart())["3013"] == (None, None)

  async def test_points_swedish_vat_on_own_accounts_at_svensk_moms(self, settings: Settings) -> None:
    await settings.account("3001", "Försäljning inom Sverige, 25 % moms")
    await settings.account("2611", "Utgående moms på försäljning inom Sverige, 25 %")
    before = await settings.chart()
    problems = await settings.refused([accounts_rule("DK", None, "3001", "2611")])
    assert [p["code"] for p in problems] == ["revenue_swedish_vat_on_eu"]
    assert await settings.chart() == before

  async def test_stores_a_swedish_rules_own_account_which_is_never_created(self, settings: Settings) -> None:
    rules = [swedish_rule("EU", "3012"), EXPORT]
    assert await settings.refused(rules) == [{"index": 0, "field": "revenue_account", "code": "account_unknown", "account": "3012"}]
    await settings.account("3012", "Försäljning varor EU-konsumenter", default_vat_rate=0.25, default_vat_treatment="standard_25")
    await settings.account("3105", "Försäljning varor till land utanför EU")
    assert (await settings.save(country_account_rules=rules))["country_account_rules"] == rules
    assert await settings.chart() == {"3012": ("standard_25", 0.25), "3105": (None, None), "3305": (None, None)}

  async def test_refuses_a_swedish_rule_outside_ruta_05(self, settings: Settings) -> None:
    await settings.account("3108", "Försäljning varor till annat EU-land, momsfri")
    assert await settings.refused([swedish_rule("EU", "3108")]) == [
      {"index": 0, "field": "revenue_account", "code": "swedish_revenue_vat_code", "account": "3108", "box": "35"}
    ]

  async def test_stores_a_sverige_row_next_to_the_other_rules(self, settings: Settings) -> None:
    # The reporting store's rules plus the Sverige row it asked for (crm#1449).
    await settings.account("3011", "Försäljning varor till privatpersoner i Sverige, 25 % moms", default_vat_rate=0.25, default_vat_treatment="standard_25")
    await settings.account("3105", "Försäljning varor till land utanför EU", default_vat_rate=0, default_vat_treatment="export_goods")
    await settings.account("3305", "Försäljning tjänster till land utanför EU")
    before = await settings.chart()
    rules = [swedish_rule("EU", "3011"), EXPORT, swedish_rule("SE", "3011")]
    assert (await settings.save(country_account_rules=rules))["country_account_rules"] == rules
    assert await settings.chart() == before

  async def test_refuses_sweden_on_own_accounts(self, settings: Settings) -> None:
    await settings.account("3011", "Försäljning", default_vat_rate=0.25, default_vat_treatment="standard_25")
    await settings.account("2611", "Utgående moms på försäljning inom Sverige, 25 %")
    assert await settings.refused([accounts_rule("SE", None, "3011", "2611")]) == [{"index": 0, "field": "country", "code": "country_sweden"}]

  async def test_names_an_account_that_is_not_in_the_chart(self, settings: Settings) -> None:
    await settings.account("3105", "Försäljning varor till land utanför EU")
    assert await settings.refused([accounts_rule("NO", 25, "3105", "2899")]) == [
      {"index": 0, "field": "vat_account", "code": "account_unknown", "account": "2899"}
    ]

  async def test_keeps_country_rules_to_shopify_stores(self, settings: Settings) -> None:
    problems = await settings.refused(OSS_RULES, platform="woocommerce", store_scope="a.se")
    assert problems == [{"index": 0, "field": "country", "code": "platform_unsupported"}]
    assert await settings.chart() == {}

  async def test_saves_the_payment_map_without_touching_the_rules(self, settings: Settings) -> None:
    await settings.save(country_account_rules=OSS_RULES)
    mapping = {"shopify_payments": {"mode": "book", "account": "1686"}}
    saved = await settings.save(payment_method_account_map=mapping)
    assert (saved["payment_method_account_map"], saved["country_account_rules"]) == (mapping, OSS_RULES)

  async def test_400_for_neither_part_or_a_malformed_rule(self, settings: Settings) -> None:
    assert (await settings.put()).status_code == 400
    malformed = [{"country": "Danmark", "vat_rate": None, "mode": "swedish"}]
    assert (await settings.put(country_account_rules=malformed)).status_code == 400


class TestPresetOssAccount:
  """A preset 3106 whose VAT code puts it in a ruta."""

  refusal = {"index": 0, "field": "revenue_account", "code": "revenue_in_declaration", "account": "3106", "box": "35"}

  @pytest.mark.parametrize(("treatment", "rate"), [("reverse_charge_eu_goods", 0), ("standard_25", 0.25), ("exempt", 0)])
  async def test_an_unused_3106_gets_vat_code_oss(self, settings: Settings, treatment: str, rate: float) -> None:
    await settings.preset_chart(treatment, rate)
    assert (await settings.save(country_account_rules=OSS_RULES))["country_account_rules"] == OSS_RULES
    assert (await settings.chart())["3106"] == ("oss", None)

  @pytest.mark.parametrize("status", ["posted", "draft"])
  async def test_refuses_once_3106_has_been_booked_on(self, settings: Settings, status: str) -> None:
    await settings.preset_chart()
    period = await insert_period(settings.session, settings.company, settings.user.id)
    await insert_entry(settings.session, settings.company, settings.user.id, period, [("1930", 500, 0), ("3106", 0, 500)], status=status)
    assert await settings.refused(OSS_RULES) == [self.refusal]
    assert (await settings.chart())["3106"] == ("reverse_charge_eu_goods", 0)
    assert "3305" not in await settings.chart()

  async def test_a_large_chart_never_hides_the_use_of_3106(self, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    # The TS filtered in PostgREST, whose 1,000-row cap could cut 3106 off; the service reads every used account.
    async def usage(*_args: Any) -> list[dict[str, Any]]:
      return [*({"account_number": str(1000 + i), "usage_count": 1} for i in range(1000)), {"account_number": "3106", "usage_count": 1}]

    monkeypatch.setattr(country_rule_settings, "get_account_usage_counts", usage)
    await settings.preset_chart()
    assert await settings.refused(OSS_RULES) == [self.refusal]

  async def test_no_usage_lookup_when_3106_already_has_vat_code_oss(self, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    async def usage(*_args: Any) -> Any:
      raise AssertionError("no lookup")

    monkeypatch.setattr(country_rule_settings, "get_account_usage_counts", usage)
    await settings.preset_chart("oss", None)
    await settings.save(country_account_rules=OSS_RULES)
    assert (await settings.chart())["3106"] == ("oss", None)

  async def test_never_changes_an_account_the_user_typed(self, settings: Settings) -> None:
    await settings.account("3013", "Försäljning Tyskland", default_vat_treatment="reverse_charge_eu_goods")
    await settings.account("2674", "Utgående moms OSS Tyskland")
    problems = await settings.refused(GERMANY)
    assert [(p["code"], p["account"]) for p in problems] == [("revenue_in_declaration", "3013")]
    assert (await settings.chart())["3013"] == ("reverse_charge_eu_goods", None)

  async def test_stores_nothing_when_the_usage_lookup_fails(self, settings: Settings) -> None:
    await settings.preset_chart()
    await break_reads(settings.session, "journal_entry_lines", "account_number")
    assert (await settings.put(country_account_rules=OSS_RULES)).status_code >= 500
    assert (await settings.stored(), (await settings.chart())["3106"]) == ([], ("reverse_charge_eu_goods", 0))

  async def test_stores_nothing_when_3106_cannot_get_vat_code_oss(self, settings: Settings) -> None:
    await settings.preset_chart("standard_25", 0.25)
    await refuse(settings.session, "chart_of_accounts", "BEFORE UPDATE")
    assert (await settings.put(country_account_rules=OSS_RULES)).status_code >= 500
    assert await settings.stored() == []
