"""Ports of src/lib/webshop-orders/__tests__/unattended-lines.test.ts (20 with its each rows) and stores.test.ts (5), ported
early with their modules by webshops.api.01. The TS's fake clients are the migrated database."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import attempt
from api.currency import riksbanken
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.salary.conftest import rename_table
from api.tests.webshops.conftest import row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import stores
from api.webshop_orders.book_order import webshop_order_row
from api.webshop_orders.stores import list_webshop_stores
from api.webshop_orders.unattended_lines import UnattendedLines, UnattendedRefusal, ZeroRateTemplate, derive_unattended_order_lines
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

MARKED = datetime(2026, 11, 20, 10, tzinfo=UTC)
CANCELLED = {"status": "cancelled", "refunded_total": 0}
SHOPIFY = {
  "platform": "shopify",
  "store_scope": "butik.myshopify.com",
  "order_date": date(2026, 10, 14),
  "paid_date": date(2026, 10, 14),
  "total": 125,
  "total_tax": 25,
  "total_sek": 125,
  "vat_breakdown": [{"rate": 25, "net": 100, "tax": 25}],
  "customer_country": "SE",
  "payment_method": "shopify_payments",
}


class Deriver:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def order(self, **overrides: Any) -> UUID:
    return await insert_order(self.session, self.company, self.user, **{**SHOPIFY, **overrides})

  async def __call__(self, order_id: UUID, settings: dict[str, Any] | None = None, **options: Any) -> UnattendedLines | UnattendedRefusal:
    order = webshop_order_row(await row(self.session, "webshop_orders", order_id))
    return await derive_unattended_order_lines(self.session, self.company, order, settings, get_logger("test"), **options)

  async def lines(self, order_id: UUID, settings: dict[str, Any] | None = None) -> list[tuple[str, float, float]]:
    outcome = await self(order_id, settings)
    assert isinstance(outcome, UnattendedLines)
    return [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in outcome.lines]


@pytest.fixture
def derive(session: AsyncSession, company: UUID, user: User) -> Deriver:
  return Deriver(session, company, user)


class TestDeriveLines:
  async def test_derives_balanced_lines(self, derive: Deriver) -> None:
    assert await derive.lines(await derive.order()) == [("1686", 125, 0), ("3001", 0, 100), ("2611", 0, 25)]

  @pytest.mark.parametrize(
    ("overrides", "code"),
    [
      ({"is_paid": False}, "WEBSHOP_ORDER_NOT_PAID"),
      ({"vat_breakdown": []}, "WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING"),
      ({"vat_breakdown": [{"rate": 19, "net": 100, "tax": 19}], "total": 119, "total_tax": 19, "total_sek": 119}, "WEBSHOP_ORDER_UNSUPPORTED_VAT_RATE"),
      ({"total": 130, "total_sek": 130}, "WEBSHOP_ORDER_RESIDUAL_TOO_LARGE"),
      (CANCELLED, "WEBSHOP_ORDER_CANCELLED_IN_STORE"),
      ({**CANCELLED, "manually_booked_at": MARKED, "manually_voided": True}, "WEBSHOP_ORDER_VOIDED"),
      ({"manually_booked_at": MARKED}, "WEBSHOP_ORDER_MANUALLY_BOOKED"),
    ],
  )
  async def test_refuses(self, derive: Deriver, overrides: dict[str, Any], code: str) -> None:
    outcome = await derive(await derive.order(**overrides), persist_fx=False)
    assert isinstance(outcome, UnattendedRefusal)
    assert outcome.code == code

  async def test_refuses_a_booked_order(self, derive: Deriver) -> None:
    period = await insert_period(derive.session, derive.company, derive.user.id)
    entry, _ = await insert_entry(derive.session, derive.company, derive.user.id, period, [("1930", 125, 0), ("3001", 0, 125)])
    outcome = await derive(await derive.order(journal_entry_id=entry))
    assert outcome == UnattendedRefusal("WEBSHOP_ORDER_ALREADY_BOOKED", {"journal_entry_id": str(entry)})

  async def test_an_exchange_rate_is_retried_and_a_dry_run_does_not_store_it(self, derive: Deriver, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await derive.order(currency="EUR", total_sek=None, exchange_rate=None)

    async def rate(*_args: Any) -> dict[str, Any] | None:
      return None

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", rate)
    assert await derive(order, persist_fx=False) == UnattendedRefusal("WEBSHOP_ORDER_FX_UNRESOLVED")

    async def found(*_args: Any) -> dict[str, Any]:
      return {"rate": Decimal(10)}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", found)
    for persist, stored in ((False, None), (True, 1250)):
      outcome = await derive(order, persist_fx=persist)
      assert isinstance(outcome, UnattendedLines)
      assert outcome.lines[0]["debit_amount"] == 1250
      assert (await row(derive.session, "webshop_orders", order))["total_sek"] == stored

  async def test_refuses_a_refund_whose_order_was_voided(self, derive: Deriver) -> None:
    # The store refunded money after the void.
    parent = await derive.order(status="cancelled", refunded_total=125, manually_booked_at=MARKED, manually_voided=True)
    refund = await derive.order(row_type="refund", parent_order_id=parent, status="refund", total=-125, total_tax=-25, total_sek=-125)
    outcome = await derive(refund)
    assert outcome == UnattendedRefusal("WEBSHOP_ORDER_REFUND_PARENT_VOIDED", {"parent_order_id": str(parent)})

  async def test_lets_no_refund_through_when_its_order_cannot_be_read(self, derive: Deriver) -> None:
    refund = await derive.order(row_type="refund", parent_order_id=await derive.order(), total=-125, total_tax=-25, total_sek=-125)
    order = webshop_order_row(await row(derive.session, "webshop_orders", refund))
    await rename_table(derive.session, "webshop_orders")
    outcome = await derive_unattended_order_lines(derive.session, derive.company, order, None, get_logger("test"))
    assert isinstance(outcome, UnattendedRefusal)
    assert outcome.code is None
    assert "refund parent lookup failed" in str(outcome.error)

  async def test_books_a_cancelled_order_the_store_refunded_money_on(self, derive: Deriver) -> None:
    assert isinstance(await derive(await derive.order(status="cancelled", refunded_total=125)), UnattendedLines)

  async def test_refuses_an_invoice_flow_payment_method(self, derive: Deriver) -> None:
    settings = {"payment_method_account_map": {"shopify_payments": {"mode": "invoice"}}}
    assert await derive(await derive.order(), settings) == UnattendedRefusal("WEBSHOP_ORDER_INVOICE_MODE_METHOD")

  async def test_refuses_a_zero_rate_account_the_country_contradicts(self, derive: Deriver) -> None:
    # WooCommerce: Shopify's country rules would refuse an unrouted DE order first.
    order = await derive.order(
      platform="woocommerce", customer_country="DE", total=100, total_tax=0, total_sek=100, vat_breakdown=[{"rate": 0, "net": 100, "tax": 0}]
    )
    zero_rate = ZeroRateTemplate("3105", "36", lambda country: country == "DE")
    outcome = await derive(order, revenue_accounts={0: "3105"}, zero_rate=zero_rate)
    assert outcome == UnattendedRefusal("WEBSHOP_ORDER_ZERO_RATE_CONTEXT_MISMATCH", {"account": "3105", "box": "36", "customer_country": "DE"})

  @pytest.mark.parametrize(
    ("country", "scopes", "account"),
    # An order to Sweden never takes the EU row's account, one to another EU country never the Sverige row's (crm#1449).
    [("SE", ("EU", "SE"), "3011"), ("DK", ("EU", "SE"), "3012"), ("SE", ("EU",), "3001")],
  )
  async def test_sweden_and_the_eu_on_accounts_of_their_own(self, derive: Deriver, country: str, scopes: tuple[str, ...], account: str) -> None:
    own = {"EU": "3012", "SE": "3011"}
    rules = [{"country": scope, "vat_rate": None, "mode": "swedish", "revenue_account": own[scope]} for scope in scopes]
    order = await derive.order(customer_country=country)
    assert await derive.lines(order, {"country_account_rules": rules}) == [("1686", 125, 0), (account, 0, 100), ("2611", 0, 25)]


class TestStores:
  async def test_one_entry_per_platform_and_store_read_one_row_at_a_time(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for scope, platform, label in (("b.se", "woocommerce", "B"), ("a.se", "woocommerce", "A"), ("a.se", "shopify", "A Shopify"), ("pos-1", "zettle", None)):
      for _ in range(3):
        await insert_order(session, company, user, store_scope=scope, platform=platform, store_label=label)
    await insert_order(session, company, user, store_scope="refunds-only.se", row_type="refund", total=-5, total_tax=0, total_sek=-5)
    other = await insert_company(session, user.id)
    await insert_order(session, other, user, store_scope="other.se")

    reads: list[int] = []

    async def counted(*args: Any) -> Any:
      read = await attempt(*args)
      reads.append(len(read.rows))
      return read

    monkeypatch.setattr(stores, "attempt", counted)
    assert [(s["platform"], s["store_scope"], s["store_label"]) for s in await list_webshop_stores(session, company)] == [
      ("shopify", "a.se", "A Shopify"),
      ("woocommerce", "a.se", "A"),
      ("woocommerce", "b.se", "B"),
      ("zettle", "pos-1", None),
    ]
    # The cost follows the number of stores: four rows, and each of the four platforms ends on an empty read.
    assert sorted(reads) == [0] * 4 + [1] * 4

  async def test_an_empty_list_without_orders(self, session: AsyncSession, company: UUID) -> None:
    assert await list_webshop_stores(session, company) == []

  async def test_raises_the_read_error(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "webshop_orders")
    with pytest.raises(DBAPIError):
      await list_webshop_stores(session, company)
