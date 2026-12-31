"""Port of src/lib/webshop-orders/__tests__/oss-underlag-load.test.ts (5 of 6): the reads behind the OSS underlag, on the migrated
database where the TS queued Supabase answers; the ECB is the double. The sixth, the paged read for a database without
get_entries_with_account_lines, has no counterpart: the function is Python here (api.common.gl_lines) and always there."""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.currency import ecb
from api.currency.ecb import EcbEuroRate, EcbRateLookup
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.salary.conftest import rename_table
from api.tests.webshops.conftest import insert
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders.oss_underlag import generate_oss_underlag, get_oss_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

GERMAN_SALE = {"platform": "shopify", "customer_country": "DE", "vat_breakdown": [{"rate": 19, "net": 1000, "tax": 190}]}


class Shop:
  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session, self.company, self.user, self.period = session, company, user, period

  async def account(self, number: str, name: str, country: str | None = None, rate: float | None = None) -> None:
    treatment = "oss" if number.startswith("3") else None
    id_ = await insert_account(self.session, self.company, self.user.id, number, account_name=name, default_vat_treatment=treatment)
    named = {"id": id_, "country": country, "rate": None if rate is None else Decimal(str(rate))}
    await self.session.execute(text("UPDATE chart_of_accounts SET oss_country = :country, oss_vat_rate = :rate WHERE id = :id"), named)

  async def entry(self, lines: dict[str, float], day: date = date(2026, 8, 15), **links: UUID) -> UUID:
    """A posted verifikat with the given credit (positive) or debit (negative) per account, balanced on 1930."""
    booked = [(number, max(-value, 0), max(value, 0)) for number, value in lines.items()]
    total = round(sum(lines.values()), 2)
    booked.append(("1930", max(total, 0), max(-total, 0)))
    entry_id, _ = await insert_entry(self.session, self.company, self.user.id, self.period, booked, entry_date=day, status="draft")
    columns = "".join(f", {column} = :{column}" for column in links)
    number = "(SELECT max(voucher_number) + 1 FROM journal_entries WHERE company_id = :c)"
    await self.session.execute(
      text(f"UPDATE journal_entries SET status = 'posted', voucher_number = {number}{columns} WHERE id = :id"), {"id": entry_id, "c": self.company, **links}
    )
    return entry_id

  async def order(self, number: str, **overrides: Any) -> UUID:
    return await insert_order(self.session, self.company, self.user, **{**GERMAN_SALE, "order_number": number, "paid_date": date(2026, 8, 15), **overrides})

  async def underlag(self) -> dict[str, Any]:
    return await generate_oss_underlag(self.session, self.company, 2026, 3)


@pytest_asyncio.fixture
async def shop(session: AsyncSession, company: UUID, user: User) -> Shop:
  return Shop(session, company, user, await insert_period(session, company, user.id))


@pytest.fixture(autouse=True)
def ecb_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
  calls: list[tuple[str, str]] = []

  async def rate(currency: str, day: str) -> EcbRateLookup:
    calls.append((currency, day))
    return EcbRateLookup(ok=True, rate=EcbEuroRate(currency, Decimal("11.331" if day == "2026-09-30" else "10.9"), day))

  monkeypatch.setattr(ecb, "fetch_ecb_euro_rate", rate)
  return calls


@pytest_asyncio.fixture
async def orders_on_the_shared_pair(shop: Shop) -> None:
  """A German order booked in Q3, and a refund booked in Q3 of a sale booked in Q2."""
  await shop.account("3106", "Försäljning varor till annat EU-land, momspliktig")
  await shop.account("2650", "Redovisningskonto för moms")
  await shop.account("2670", "Utgående moms på försäljning inom EU, OSS")
  sold = await shop.entry({"3106": 200, "2670": 38}, date(2026, 5, 10))
  parent = await shop.order("#1000", journal_entry_id=sold, paid_date=date(2026, 5, 10))
  await shop.order("#1001", journal_entry_id=await shop.entry({"3106": 1000, "2670": 190}))
  taken_back = await shop.entry({"3106": -200, "2670": -38}, date(2026, 8, 20))
  buckets = [{"rate": 19, "net": 200, "tax": 38}]
  await shop.order("#1000", journal_entry_id=taken_back, row_type="refund", parent_order_id=parent, vat_breakdown=buckets)
  # On no OSS account, and the last day of the quarter before: neither is read.
  await shop.entry({"3001": 500, "2611": 125})
  await shop.entry({"3106": 100, "2670": 19}, date(2026, 6, 30))


GERMAN_ROW = {
  "country": "DE",
  "vat_rate": 19,
  "net_eur": Decimal("88.25"),
  "vat_eur": Decimal("16.77"),
  "net_sek": 1000,
  "vat_sek": 190,
  "rate_mismatch": False,
}
Q2 = {"year": 2026, "quarter": 2, "label": "Q2 2026"}


class TestGenerateOssUnderlag:
  @pytest.mark.usefixtures("orders_on_the_shared_pair")
  async def test_reads_the_quarters_verifikat_their_orders_and_the_refunded_orders_quarters(self, shop: Shop, ecb_calls: list[tuple[str, str]]) -> None:
    result = await shop.underlag()
    assert result["rows"] == [{**GERMAN_ROW, "order_count": 1, "voucher_count": 0}]
    # -38 / 10.9 at the Q2 rate.
    assert result["corrections"] == [{"country": "DE", "period": Q2, "vat_eur": Decimal("-3.49"), "vat_sek": -38, "refund_count": 1, "voucher_count": 0}]
    assert (result["ledger_vat_sek"], result["unaccounted"], result["warnings"]) == (152, [], [])
    # Orders on the shared pair: no account names a country, and none waits for one.
    assert result["accounts"] == []
    assert ecb_calls == [("SEK", "2026-06-30"), ("SEK", "2026-09-30")]

  async def test_places_the_verifikat_that_book_no_order_and_reads_the_quarter_a_storno_corrects(self, shop: Shop) -> None:
    await shop.account("3149", "Försäljning OSS Tyskland 19 %", "DE", 19)
    await shop.account("3150", "Försäljning OSS Frankrike 20 %")
    # 2650 never holds OSS VAT (the chart refuses a country on it, as the TS's mock did not); 2672 names no country yet.
    await shop.account("2650", "Redovisningskonto för moms")
    await shop.account("2671", "Utgående moms OSS Tyskland", "DE")
    await shop.account("2672", "Utgående moms OSS Frankrike")
    earlier = await shop.entry({"3149": 500, "2671": 95}, date(2026, 6, 1))
    await shop.entry({"3149": 1000, "2671": 190})
    await shop.entry({"3149": -500, "2671": -95}, reverses_id=earlier)
    waiting = await shop.entry({"3150": 300})
    settled = await shop.entry({"2650": 80})

    result = await shop.underlag()

    assert result["rows"] == [{**GERMAN_ROW, "order_count": 0, "voucher_count": 1}]
    assert result["corrections"] == [{"country": "DE", "period": Q2, "vat_eur": Decimal("-8.72"), "vat_sek": -95, "refund_count": 0, "voucher_count": 1}]
    assert [voucher["journal_entry_id"] for voucher in result["unaccounted"]] == [str(waiting)]
    assert str(settled) not in json.dumps(result, default=str)
    keys = ("account_number", "kind", "country", "vat_rate", "suggested_country", "suggested_vat_rate", "blocks_vouchers")
    assert [tuple(account[key] for key in keys) for account in result["accounts"]] == [
      ("2671", "vat", "DE", None, None, None, False),
      ("2672", "vat", None, None, "FR", None, False),
      ("3149", "sales", "DE", 19, None, None, False),
      ("3150", "sales", None, None, "FR", 20, True),
    ]

  async def test_reads_a_vat_account_a_country_rule_names_for_one_country_as_that_countrys(self, shop: Shop) -> None:
    await shop.account("3149", "Försäljning OSS Tyskland 19 %", "DE", 19)
    await shop.account("3150", "Försäljning OSS Frankrike 20 %", "FR", 20)
    # Neither VAT account names a country on its own row: the rules do.
    rules = [
      {"country": country, "vat_rate": None, "mode": "accounts", "revenue_account": revenue, "vat_account": vat}
      for country, revenue, vat in (("DE", "3149", "2671"), ("FR", "3150", "2672"))
    ]
    # Rules that say nothing about OSS: Swedish VAT on EU sales, and an export.
    rules.append({"country": "EU", "vat_rate": None, "mode": "swedish"})
    rules.append({"country": "NON_EU", "vat_rate": 0, "mode": "accounts", "revenue_account": "3105", "vat_account": None})
    await insert(
      shop.session,
      "webshop_store_settings",
      company_id=shop.company,
      user_id=shop.user.id,
      platform="shopify",
      store_scope="butik.myshopify.com",
      country_account_rules=json.dumps(rules),
    )
    # Germany's VAT is booked 10 kr too high; France's is right.
    await shop.entry({"3149": 1000, "3150": 500, "2671": 200, "2672": 100})
    await shop.entry({"3105": 700})

    result = await shop.underlag()

    # Shared between the two, the 10 kr would spread over both rows and mark both.
    assert [(row["country"], row["vat_sek"], row["rate_mismatch"]) for row in result["rows"]] == [("DE", 200, True), ("FR", 100, False)]
    assert result["unaccounted"] == []

  async def test_looks_for_the_quarters_unbooked_orders_among_shopify_rows_to_other_eu_countries(self, shop: Shop) -> None:
    before, within, after = date(2026, 6, 30), date(2026, 9, 30), date(2026, 10, 1)
    await shop.order("#paid", order_date=before, paid_date=date(2026, 7, 1))
    # Paid in the quarter, or (without a paid date) ordered in it.
    await shop.order("#ordered", order_date=within, paid_date=None)
    await shop.order("#ordered-before", order_date=before, paid_date=None)
    await shop.order("#paid-after", order_date=within, paid_date=after)
    await shop.order("#sweden", customer_country="SE")
    await shop.order("#norway", customer_country="NO")
    await shop.order("#woo", platform="woocommerce")

    result = await shop.underlag()
    assert [(warning["code"], warning["order_numbers"]) for warning in result["warnings"]] == [("unbooked_orders", ["#ordered", "#paid"])]
    assert (result["rows"], result["nil_return"]) == ([], False)

  async def test_an_order_a_storno_released_is_unbooked_and_one_marked_on_an_oss_verifikat_counts(self, shop: Shop) -> None:
    released = await shop.entry({"3106": 1000, "2670": 190})
    await shop.entry({"3106": -1000, "2670": -190}, reverses_id=released)
    await shop.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": released})
    await shop.order("#released", journal_entry_id=released)
    await shop.order("#marked", manually_booked_journal_entry_id=await shop.entry({"3106": 1000, "2670": 190}))

    result = await shop.underlag()
    assert [(row["order_count"], row["vat_sek"]) for row in result["rows"]] == [(1, 190)]
    assert [(warning["code"], warning["order_numbers"]) for warning in result["warnings"]] == [("unbooked_orders", ["#released"])]

  @pytest.mark.usefixtures("orders_on_the_shared_pair")
  async def test_reads_no_other_companys_books(self, shop: Shop) -> None:
    result = await generate_oss_underlag(shop.session, await insert_company(shop.session, shop.user.id), 2026, 3)
    assert (result["rows"], result["corrections"], result["nil_return"]) == ([], [], True)


class TestGetOssUnderlag:
  @pytest.mark.parametrize("table", ["journal_entry_lines", "chart_of_accounts", "webshop_orders"])
  async def test_answers_oss_underlag_failed_when_the_ledger_or_the_orders_cannot_be_read(self, shop: Shop, table: str) -> None:
    await rename_table(shop.session, table)
    with capture_logs() as logs:
      outcome = await get_oss_underlag(shop.session, shop.company, shop.user.id, {"year": 2026, "quarter": 3}, log=get_logger("test"))
    reason = "Något gick fel. Försök igen, och kontakta support om det fortsätter."
    assert outcome == {"ok": False, "code": "OSS_UNDERLAG_FAILED", "details": {"reason": reason}}
    assert [(entry["log_level"], entry["event"]) for entry in logs] == [("error", "OSS underlag failed")]
    # The request's transaction survives the failed read.
    assert (await shop.session.execute(text("SELECT 1"))).scalar_one() == 1

  @pytest.mark.usefixtures("orders_on_the_shared_pair")
  async def test_the_routes_answer_it_as_json_and_as_a_workbook(self, client: httpx.AsyncClient) -> None:
    response = await client.get("/webshop-orders/oss-underlag?year=2026&quarter=3")
    data = response.json()["data"]
    assert data["rows"] == [{**GERMAN_ROW, "net_eur": 88.25, "vat_eur": 16.77, "order_count": 1, "voucher_count": 0}]
    assert data["rates"][0] == {"currency": "SEK", "for_date": "2026-06-30", "rate": 10.9, "rate_date": "2026-06-30", "unavailable": False}
    assert (await client.get("/webshop-orders/oss-underlag/xlsx?year=2026&quarter=3")).status_code == 200
