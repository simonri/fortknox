"""Port of src/extensions/general/shopify/__tests__/order-sync.test.ts.

The TS mocked Supabase and the ingest; here the connection is a real row and the synced orders land in webshop_orders. Shopify's
client is the double, and the ingest where a case needs it to fail."""

import asyncio
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.rows import pg_row
from api.models.user import User
from api.settings import settings
from api.shopify import api_client, order_sync
from api.shopify.api_client import OrdersPage, ShopifySession
from api.shopify.credentials import encrypt_credential
from api.shopify.order_sync import (
  RefundVat,
  build_refund_vat_breakdown,
  build_vat_breakdown,
  map_line_items,
  map_order_to_webshop_row,
  map_refund_to_webshop_row,
  order_amount_unparseable,
  order_country_of,
  order_qualifies,
  resolve_window_start_iso,
  shipping_country_of,
  shopify_order_external_id,
  shopify_refund_external_id,
  shopify_shop_scope,
  sync_shopify_orders,
)
from api.shopify.repository import ShopifyRepository
from api.shopify.types import ShopifyOrder
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.shopify_orders import PRODUCT, conn, digital_line, line_item, make_order, make_refund, money, shipping_line, tax_line, unflagged_line
from api.webshop_orders import ingest
from api.webshop_orders.types import WebshopOrderUpsert, WebshopOrderUpsertResult
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SHOP = "minbutik.myshopify.com"
CONNECTION = {"id": "conn-1", "shop_name": "Testbutiken"}
CONNECTED = datetime(2026, 7, 1, tzinfo=UTC)


def order_row(order: ShopifyOrder) -> WebshopOrderUpsert:
  [mapped] = map_order_to_webshop_row(CONNECTION, "s", order)
  return mapped


def refund_row(order: ShopifyOrder, **refund: Any) -> WebshopOrderUpsert:
  [mapped] = map_refund_to_webshop_row(CONNECTION, "s", order, make_refund(**refund))
  return mapped


class TestFrozenExternalIdFormats:
  """The exact persisted formats. If one of these fails, you are about to orphan every previously imported Shopify row: do not
  update the expectation without a coordinated backfill."""

  def test_order_id_format_is_frozen(self) -> None:
    assert shopify_order_external_id(SHOP, "1042") == "shopify_minbutik.myshopify.com_order_1042"

  def test_refund_id_format_is_frozen(self) -> None:
    assert shopify_refund_external_id(SHOP, "77") == "shopify_minbutik.myshopify.com_refund_77"

  def test_shop_scope_is_the_stored_shop_domain(self) -> None:
    assert shopify_shop_scope(SHOP) == SHOP

  def test_retired_feed_import_source_is_frozen(self) -> None:
    assert order_sync.SHOPIFY_IMPORT_SOURCE == "shopify"


def test_order_qualifies_requires_a_paid_financial_status_and_excludes_test_orders() -> None:
  for status in ("PAID", "PARTIALLY_REFUNDED", "REFUNDED"):
    assert order_qualifies(make_order(displayFinancialStatus=status)) is True
  for status in ("PENDING", "AUTHORIZED", "PARTIALLY_PAID", None):
    assert order_qualifies(make_order(displayFinancialStatus=status)) is False
  assert order_qualifies(make_order(test=True)) is False


class TestBuildVatBreakdown:
  def test_derives_per_rate_nets_from_the_order_level_tax_lines(self) -> None:
    assert build_vat_breakdown(make_order()) == [{"rate": 25, "net": 1000, "tax": 250}]

  def test_handles_mixed_rates_highest_first(self) -> None:
    order = make_order(totalPriceSet=money("1362.00"), taxLines=[tax_line(12, "12.00"), tax_line(25, "250.00")])
    # 25%: net 1000 + 250; 12%: net 100 + 12 = 1362 total, no remainder.
    assert build_vat_breakdown(order) == [{"rate": 25, "net": 1000, "tax": 250}, {"rate": 12, "net": 100, "tax": 12}]

  def test_books_the_uncovered_remainder_as_a_zero_bucket(self) -> None:
    order = make_order(totalPriceSet=money("1750.00"))
    assert build_vat_breakdown(order) == [{"rate": 25, "net": 1000, "tax": 250}, {"rate": 0, "net": 500, "tax": 0}]

  def test_maps_an_entirely_untaxed_order_to_one_zero_bucket(self) -> None:
    assert build_vat_breakdown(make_order(totalPriceSet=money("900.00"), taxLines=[])) == [{"rate": 0, "net": 900, "tax": 0}]

  def test_leaves_ore_level_drift_to_the_booking_residual(self) -> None:
    assert build_vat_breakdown(make_order(totalPriceSet=money("1250.30"))) == [{"rate": 25, "net": 1000, "tax": 250}]

  def test_refuses_a_breakdown_when_a_charged_tax_has_no_reported_rate(self) -> None:
    assert build_vat_breakdown(make_order(taxLines=[tax_line(None, "250.00")])) == []

  def test_refuses_a_breakdown_whose_buckets_exceed_the_charged_total(self) -> None:
    assert build_vat_breakdown(make_order(totalPriceSet=money("500.00"))) == []

  def test_empty_for_zero_or_unparseable_totals(self) -> None:
    assert build_vat_breakdown(make_order(totalPriceSet=money("0.00"))) == []
    assert build_vat_breakdown(make_order(totalPriceSet=money("nope"))) == []


class TestBuildRefundVatBreakdown:
  def test_prorates_the_parent_orders_mix_by_refund_order_ratio(self) -> None:
    # 250 / 1250 = 20% of {net 1000, tax 250}.
    assert build_refund_vat_breakdown(make_order(), make_refund()) == RefundVat([{"rate": 25, "net": 200, "tax": 50}], 50)  # type: ignore[typeddict-item]

  def test_still_prorates_the_parent_total_tax_when_per_rate_bucketing_is_refused(self) -> None:
    # The refund row must still carry the moms reversal (total_tax), which the booking dialog's ratio-inference fallback turns
    # into an editable bucket instead of a silent 0%-refund.
    order = make_order(taxLines=[tax_line(None, "250.00")])
    assert build_refund_vat_breakdown(order, make_refund()) == RefundVat([], 50)

  def test_zero_tax_when_the_parent_genuinely_carried_none(self) -> None:
    order = make_order(totalPriceSet=money("900.00"), taxLines=[])
    assert build_refund_vat_breakdown(order, make_refund()).total_tax == 0

  def test_empty_breakdown_for_zero_amount_refunds(self) -> None:
    assert build_refund_vat_breakdown(make_order(), make_refund(totalRefundedSet=money("0"))) == RefundVat([], 0)


class TestMapLineItems:
  EXPECTED = {"name": PRODUCT, "quantity": 2, "total": 1000, "total_tax": 250, "vat_rate": 25}

  def test_decomposes_tax_inclusive_lines_into_net_and_tax_with_the_line_rate(self) -> None:
    assert map_line_items(make_order()) == [self.EXPECTED]

  def test_keeps_tax_exclusive_line_totals_as_the_net(self) -> None:
    order = make_order(taxesIncluded=False, lineItems=conn(line_item(PRODUCT, 2, "1000.00", tax_line(25, "250.00"))))
    assert map_line_items(order) == [self.EXPECTED]

  def test_includes_shipping_as_its_own_line(self) -> None:
    order = make_order(
      totalPriceSet=money("1329.00"), taxLines=[tax_line(25, "265.80")], shippingLines=conn(shipping_line(None, "79.00", tax_line(25, "15.80")))
    )
    [product, shipping] = map_line_items(order)
    assert product == self.EXPECTED
    assert {k: str(v) for k, v in shipping.items()} == {"name": "Frakt", "quantity": "1.0", "total": "63.2", "total_tax": "15.8", "vat_rate": "25.0"}

  def test_marks_untaxed_lines_zero_and_skips_free_shipping(self) -> None:
    order = make_order(lineItems=conn(line_item(PRODUCT, 1, "1250.00")), shippingLines=conn(shipping_line("Gratis", "0.00")))
    assert map_line_items(order) == [{"name": PRODUCT, "quantity": 1, "total": 1250, "total_tax": 0, "vat_rate": 0}]

  def test_drops_the_snapshot_when_the_parts_do_not_reconstruct_the_charged_total(self) -> None:
    # Cart-level discount: 100 kr off the total that discountedTotalSet does not carry. An invoice from these lines would overbill.
    assert map_line_items(make_order(totalPriceSet=money("1150.00"))) == []

  def test_drops_the_snapshot_when_the_line_item_page_is_truncated(self) -> None:
    assert map_line_items(make_order(lineItems=conn(line_item(PRODUCT, 2, "1250.00", tax_line(25, "250.00")), more=True))) == []

  def test_drops_the_snapshot_when_the_shipping_line_page_is_truncated(self) -> None:
    assert map_line_items(make_order(shippingLines=conn(more=True))) == []

  def test_stores_no_vat_rate_for_a_part_taxed_at_two_different_rates(self) -> None:
    taxes = [tax_line(25, "250.00"), tax_line(12, "12.00")]
    order = make_order(totalPriceSet=money("1370.00"), taxLines=taxes, lineItems=conn(line_item("Paket", 1, "1370.00", *taxes)))
    assert map_line_items(order) == [{"name": "Paket", "quantity": 1, "total": 1108, "total_tax": 262, "vat_rate": None}]


COMMON_ROW = {
  "platform": "shopify",
  "store_scope": SHOP,
  "store_label": "Testbutiken",
  "connection_id": "conn-1",
  "order_number": "#1042",
  "is_paid": True,
  "currency": "SEK",
  "customer_name": None,
  "customer_company": None,
  "customer_email": None,
  "customer_orgnr": None,
  "customer_country": "SE",
  "ships_nothing": False,
  "payment_method": "Klarna",
  "payment_method_title": "Klarna",
  "gateway_reference": None,
  "refunded_total": 0,
}


class TestMapOrderToWebshopRow:
  def test_maps_a_paid_order_to_a_full_upsert_row(self) -> None:
    assert map_order_to_webshop_row(CONNECTION, SHOP, make_order()) == [
      {
        **COMMON_ROW,
        "row_type": "order",
        "parent_external_id": None,
        "external_id": "shopify_minbutik.myshopify.com_order_1042",
        "platform_order_id": "1042",
        "status": "paid",
        "order_date": "2026-08-01",
        "paid_date": "2026-08-01",
        "total": 1250,
        "total_tax": 250,
        "vat_breakdown": [{"rate": 25, "net": 1000, "tax": 250}],
        "line_items": [{"name": PRODUCT, "quantity": 2, "total": 1000, "total_tax": 250, "vat_rate": 25}],
      }
    ]

  def test_uppercases_the_currency_and_reports_the_summed_refund_total(self) -> None:
    mapped = order_row(
      make_order(
        totalPriceSet=money("1250.00", "eur"),
        displayFinancialStatus="PARTIALLY_REFUNDED",
        refunds=[make_refund(), make_refund(legacyResourceId="78")],
      )
    )
    assert (mapped["currency"], mapped["status"], mapped["refunded_total"]) == ("EUR", "partially_refunded", 500)

  def test_takes_the_cancelled_status_from_cancelled_at_whatever_the_financial_status(self) -> None:
    cancelled_at = "2026-08-02T08:00:00Z"
    assert order_row(make_order(cancelledAt=cancelled_at, displayFinancialStatus="REFUNDED"))["status"] == "cancelled"
    assert order_row(make_order(cancelledAt=cancelled_at))["status"] == "cancelled"
    assert order_row(make_order())["status"] == "paid"

  def test_joins_multiple_gateways_into_the_title_and_keys_on_the_first(self) -> None:
    mapped = order_row(make_order(paymentGatewayNames=["Shopify Payments", "gift_card"]))
    assert (mapped["payment_method"], mapped["payment_method_title"]) == ("Shopify Payments", "Shopify Payments, gift_card")

  def test_leaves_the_payment_method_empty_when_no_gateways_are_reported(self) -> None:
    mapped = order_row(make_order(paymentGatewayNames=[]))
    assert (mapped["payment_method"], mapped["payment_method_title"]) == (None, None)

  @pytest.mark.parametrize(
    ("day", "clock", "swedish"),
    [
      ("2026-10-31", "23:30", "2026-11-01"),  # winter time: 00:30 on 1 November in Stockholm
      ("2026-08-31", "22:30", "2026-09-01"),  # summer time: 00:30 on 1 September
      ("2026-08-31", "21:30", "2026-08-31"),  # still 23:30 on 31 August there
    ],
  )
  def test_dates_an_order_on_the_swedish_day(self, day: str, clock: str, swedish: str) -> None:
    mapped = order_row(make_order(createdAt=f"{day}T{clock}:00Z", processedAt=f"{day}T{clock}:59Z"))
    assert (mapped["order_date"], mapped["paid_date"]) == (swedish, swedish)

  def test_dates_a_refund_on_the_swedish_day_too(self) -> None:
    mapped = refund_row(make_order(), createdAt="2026-10-31T23:30:00Z")
    assert (mapped["order_date"], mapped["paid_date"]) == ("2026-11-01", "2026-11-01")

  def test_skips_unpaid_test_zero_total_and_unparseable_orders(self) -> None:
    unparseable = make_order(totalPriceSet=money("nope"))
    for order in (make_order(displayFinancialStatus="PENDING"), make_order(test=True), make_order(totalPriceSet=money("0.00")), unparseable):
      assert map_order_to_webshop_row(CONNECTION, "s", order) == []
    assert order_amount_unparseable(unparseable) is True

  def test_stores_a_foreign_shipping_country_as_the_destination(self) -> None:
    # An EU distance sale (OSS) and an export outside the EU: the account choice downstream keys on exactly this column.
    assert order_row(make_order(shippingAddress={"countryCodeV2": "DE"}))["customer_country"] == "DE"
    assert order_row(make_order(shippingAddress={"countryCodeV2": "no"}))["customer_country"] == "NO"

  def test_keeps_the_country_empty_for_a_goods_order_without_a_shipping_address(self) -> None:
    # Local pickup: physical goods, no destination. The billing country is never a stand-in for where goods go.
    assert order_row(make_order(shippingAddress=None))["customer_country"] is None

  def test_stores_the_billing_country_for_an_order_with_nothing_to_ship(self) -> None:
    mapped = order_row(
      make_order(shippingAddress=None, billingAddress={"countryCodeV2": "de"}, lineItems=conn(digital_line("E-bok", "1250.00", tax_line(25, "250.00"))))
    )
    assert mapped["customer_country"] == "DE"
    # The rest of the row is the ordinary order row.
    assert mapped["total"] == 1250
    assert mapped["vat_breakdown"] == [{"rate": 25, "net": 1000, "tax": 250}]

  def test_marks_an_order_with_nothing_to_ship_and_its_refunds(self) -> None:
    digital = make_order(shippingAddress=None, billingAddress={"countryCodeV2": "US"}, lineItems=conn(digital_line("E-bok", "1250.00")))
    assert order_row(digital)["ships_nothing"] is True
    assert refund_row(digital)["ships_nothing"] is True

  @pytest.mark.parametrize(
    "line_items",
    [
      conn(digital_line("Kurs", "100.00"), line_item("Bok", 1, "1150.00")),
      conn(unflagged_line("Kurs", "1250.00")),
      conn(digital_line("Kurs", "1250.00"), more=True),
    ],
  )
  def test_does_not_mark_an_order_that_may_ship(self, line_items: Any) -> None:
    order = make_order(lineItems=line_items)
    assert order_row(order)["ships_nothing"] is False
    assert refund_row(order)["ships_nothing"] is False

  @pytest.mark.parametrize("billing", [None, {"countryCodeV2": None}])
  def test_keeps_the_country_empty_when_the_store_withholds_the_billing_address(self, billing: Any) -> None:
    order = make_order(shippingAddress=None, billingAddress=billing, lineItems=conn(digital_line("E-bok", "1250.00")))
    assert order_row(order)["customer_country"] is None

  def test_keeps_the_country_empty_when_the_run_stopped_asking_for_addresses(self) -> None:
    order = make_order(lineItems=conn(digital_line("E-bok", "1250.00")))
    del order["shippingAddress"], order["billingAddress"]
    assert order_row(order)["customer_country"] is None


class TestOrderCountryOf:
  DIGITAL = conn(digital_line("Kurs", "100.00"))

  def test_prefers_the_shipping_country_over_billing_for_a_goods_order(self) -> None:
    assert order_country_of(make_order(shippingAddress={"countryCodeV2": "NO"})) == "NO"

  def test_keeps_a_shipping_country_that_a_digital_order_happens_to_carry(self) -> None:
    assert order_country_of(make_order(shippingAddress={"countryCodeV2": "FI"}, lineItems=self.DIGITAL)) == "FI"

  def test_falls_back_to_billing_only_when_no_line_needs_shipping(self) -> None:
    mixed = conn(digital_line("Kurs", "100.00"), line_item("Bok", 1, "1150.00"))
    assert order_country_of(make_order(shippingAddress=None, lineItems=mixed)) is None
    assert order_country_of(make_order(shippingAddress=None, lineItems=self.DIGITAL)) == "DK"

  def test_treats_an_unknown_line_or_a_truncated_page_as_possibly_shipping(self) -> None:
    for line_items in (conn(unflagged_line("Kurs", "100.00")), conn(digital_line("Kurs", "100.00"), more=True), conn()):
      assert order_country_of(make_order(shippingAddress=None, lineItems=line_items)) is None

  @pytest.mark.parametrize("code", ["ZZ", "Germany", ""])
  def test_treats_the_unknown_region_and_junk_on_the_billing_address_as_no_country(self, code: str) -> None:
    assert order_country_of(make_order(shippingAddress=None, billingAddress={"countryCodeV2": code}, lineItems=self.DIGITAL)) is None


class TestShippingCountryOf:
  def test_returns_the_upper_cased_iso_code(self) -> None:
    assert shipping_country_of({"shippingAddress": {"countryCodeV2": "fi"}}) == "FI"

  @pytest.mark.parametrize(
    "order",
    [
      {"shippingAddress": {"countryCodeV2": None}},
      {"shippingAddress": {"countryCodeV2": "ZZ"}},
      {"shippingAddress": {"countryCodeV2": "Sweden"}},
      {"shippingAddress": None},
      {},
    ],
  )
  def test_treats_a_withheld_field_the_unknown_region_and_junk_as_no_country(self, order: Mapping[str, Any]) -> None:
    assert shipping_country_of(order) is None


class TestMapRefundToWebshopRow:
  def test_maps_a_refund_to_a_negative_row_parented_to_its_order(self) -> None:
    assert map_refund_to_webshop_row(CONNECTION, SHOP, make_order(), make_refund()) == [
      {
        **COMMON_ROW,
        "row_type": "refund",
        "parent_external_id": "shopify_minbutik.myshopify.com_order_1042",
        "external_id": "shopify_minbutik.myshopify.com_refund_77",
        "platform_order_id": "77",
        "status": "refund",
        "order_date": "2026-08-03",
        "paid_date": "2026-08-03",
        "total": -250,
        "total_tax": -50,
        "vat_breakdown": [{"rate": 25, "net": 200, "tax": 50}],
        "line_items": [],
      }
    ]

  def test_skips_zero_amount_refunds(self) -> None:
    assert map_refund_to_webshop_row(CONNECTION, "s", make_order(), make_refund(totalRefundedSet=money("0"))) == []

  def test_takes_its_orders_destination_country(self) -> None:
    assert refund_row(make_order(shippingAddress={"countryCodeV2": "NO"}))["customer_country"] == "NO"
    assert refund_row(make_order(shippingAddress=None))["customer_country"] is None
    assert refund_row(make_order(shippingAddress=None, lineItems=conn(digital_line("E-bok", "1250.00"))))["customer_country"] == "DK"


def page(*orders: ShopifyOrder, more: bool = False, cursor: str | None = None, withheld: bool = False) -> OrdersPage:
  return OrdersPage(orders=list(orders), has_next_page=more, end_cursor=cursor, addresses_withheld=withheld)


class Revoked(Exception):
  pass


class Store:
  """The connected store: its pages, answered in order, and one sync of the connection."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.pages: list[OrdersPage | Exception] = []
    self.asked: list[dict[str, Any]] = []
    self.delay = 0.0
    self.token = AsyncSpy(ShopifySession(SHOP, "token-1"))
    self.cursors: list[datetime] = []

    async def list_orders_page(_store: ShopifySession, **options: Any) -> OrdersPage:
      self.asked.append(options)
      await asyncio.sleep(self.delay)
      answer = self.pages.pop(0) if self.pages else page()
      if isinstance(answer, Exception):
        raise answer
      return answer

    update_connection = ShopifyRepository.update_connection

    async def recorded(repository: ShopifyRepository, connection_id: str, **columns: Any) -> None:
      if "last_order_synced_at" in columns:
        self.cursors.append(columns["last_order_synced_at"])
      await update_connection(repository, connection_id, **columns)

    monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "test-key")
    monkeypatch.setattr(api_client, "create_shopify_session", self.token)
    monkeypatch.setattr(api_client, "list_orders_page", list_orders_page)
    monkeypatch.setattr(api_client, "is_revoked_credentials_error", lambda error: isinstance(error, Revoked))
    monkeypatch.setattr(ShopifyRepository, "update_connection", recorded)

  async def connect(self, **columns: Any) -> dict[str, Any]:
    values = {
      "company_id": self.company,
      "user_id": self.user.id,
      "shop_domain": SHOP,
      "shop_name": "Testbutiken",
      "status": "active",
      "client_id_encrypted": encrypt_credential("client-id"),
      "client_secret_encrypted": encrypt_credential("client-secret"),
      "error_message": "Senaste felet",
      "connected_at": CONNECTED,
      "created_at": CONNECTED,
      **columns,
    }
    return await self.connection(await insert(self.session, "shopify_connections", **values))

  async def connection(self, connection_id: Any) -> dict[str, Any]:
    return pg_row(await row(self.session, "shopify_connections", connection_id))

  async def orders(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM webshop_orders WHERE company_id = :c ORDER BY external_id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]


@pytest.fixture
def store(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Store:
  return Store(session, company, user, monkeypatch)


def is_now(moment: datetime) -> bool:
  return abs((datetime.now(UTC) - moment).total_seconds()) < 60


@pytest.mark.asyncio
class TestSyncShopifyOrders:
  async def test_upserts_order_and_refund_rows_and_advances_the_cursor(self, store: Store) -> None:
    connection = await store.connect()
    store.pages = [page(make_order(displayFinancialStatus="PARTIALLY_REFUNDED", refunds=[make_refund()]))]
    summary = await sync_shopify_orders(store.session, connection)
    assert summary.to_wire() == {
      "fetched": 1,
      "refundsFetched": 1,
      "inserted": 2,
      "updated": 0,
      "unchanged": 0,
      "frozenFlagged": 0,
      "crossMarked": 0,
      "errors": 0,
    }
    [order, refund] = await store.orders()
    assert (order["external_id"], order["user_id"]) == ("shopify_minbutik.myshopify.com_order_1042", store.user.id)
    assert (refund["external_id"], refund["parent_order_id"]) == ("shopify_minbutik.myshopify.com_refund_77", order["id"])
    assert (order["total"], order["total_sek"], order["refunded_total"], refund["total"], refund["total_tax"]) == (1250, 1250, 250, -250, -50)
    assert order["vat_breakdown"] == [{"rate": 25, "net": 1000, "tax": 250}]

    # Cursor persisted from the page's max updatedAt, and any stale error_message is cleared on progress. A fully-listed window
    # then advances the watermark to the run start time.
    [paged, watermark] = store.cursors
    assert paged == datetime(2026, 8, 1, 9, 5, tzinfo=UTC)
    assert is_now(watermark)
    stored = await store.connection(connection["id"])
    assert stored["error_message"] is None
    assert datetime.fromisoformat(stored["last_order_synced_at"]) == watermark == datetime.fromisoformat(connection["last_order_synced_at"])
    # has_next_page False terminates without a second list call.
    assert len(store.asked) == 1

  async def test_a_repeated_run_changes_nothing(self, store: Store) -> None:
    connection = await store.connect()
    order = make_order(refunds=[make_refund()], shippingLines=conn(), totalPriceSet=money("1329.90"))
    store.pages = [page(order), page(order)]
    await sync_shopify_orders(store.session, connection)
    summary = await sync_shopify_orders(store.session, connection)
    assert (summary.inserted, summary.updated, summary.unchanged) == (0, 0, 2)

  async def test_walks_relay_cursors_within_one_fixed_window(self, store: Store) -> None:
    second = make_order(legacyResourceId="1043", name="#1043", updatedAt="2026-08-02T08:00:00Z")
    store.pages = [page(make_order(), more=True, cursor="cursor-1"), page(second)]
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert summary.fetched == 2
    # The window is fixed for the whole run; only the cursor moves.
    assert [(asked["after"], asked["updated_at_min"]) for asked in store.asked] == [
      (None, "2026-07-01T00:00:00.000Z"),
      ("cursor-1", "2026-07-01T00:00:00.000Z"),
    ]

  async def test_asks_for_the_order_addresses_on_every_page_by_default(self, store: Store) -> None:
    store.pages = [page(make_order())]
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert store.asked[0]["include_addresses"] is True
    assert "shippingCountryWithheld" not in summary.to_wire()
    assert [o["customer_country"] for o in await store.orders()] == ["SE"]

  async def test_stores_a_country_for_a_digital_only_store(self, store: Store) -> None:
    def ebook(order_id: str, billing: str) -> ShopifyOrder:
      return make_order(
        legacyResourceId=order_id, shippingAddress=None, billingAddress={"countryCodeV2": billing}, lineItems=conn(digital_line("E-bok", "1250.00"))
      )

    store.pages = [page(ebook("2001", "US"), ebook("2002", "CH"))]
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert summary.shipping_country_withheld is False
    assert [(o["customer_country"], o["ships_nothing"]) for o in await store.orders()] == [("US", True), ("CH", True)]

  async def test_keeps_syncing_without_countries_when_the_store_withholds_addresses(self, store: Store) -> None:
    # What list_orders_page reports for Shopify's protected-data refusal: the page is complete, without any address.
    withheld = make_order(shippingAddress=None, displayFinancialStatus="PARTIALLY_REFUNDED", refunds=[make_refund()])
    second = make_order(legacyResourceId="1043", name="#1043", updatedAt="2026-08-02T08:00:00Z")
    del second["shippingAddress"]
    store.pages = [page(withheld, more=True, cursor="cursor-1", withheld=True), page(second)]
    connection = await store.connect()
    summary = await sync_shopify_orders(store.session, connection)
    assert summary.to_wire()["shippingCountryWithheld"] is True
    assert "revoked" not in summary.to_wire()
    assert summary.fetched == 2
    # The refusal is app-level, so the rest of the run stops asking.
    assert [asked["include_addresses"] for asked in store.asked] == [True, False]
    assert [(o["row_type"], o["customer_country"]) for o in await store.orders()] == [("order", None), ("order", None), ("refund", None)]
    # Never treated as a connection problem: no revoke, cursor still advances.
    assert (await store.connection(connection["id"]))["status"] == "active"
    assert store.cursors

  async def test_re_polls_with_a_24h_overlap_from_the_persisted_cursor(self, store: Store) -> None:
    await sync_shopify_orders(store.session, await store.connect(last_order_synced_at=datetime(2026, 8, 5, 12, tzinfo=UTC)))
    assert store.asked[0]["updated_at_min"] == "2026-08-04T12:00:00.000Z"

  async def test_holds_the_cursor_below_a_page_whose_upsert_reported_errors(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    # Two orders so the assertion distinguishes "first updatedAt minus 1s" (the floor rule) from "max updatedAt minus 1s".
    store.pages = [page(make_order(), make_order(legacyResourceId="1043", updatedAt="2026-08-02T08:00:00Z"))]
    monkeypatch.setattr(ingest, "upsert_webshop_orders", AsyncSpy(WebshopOrderUpsertResult(inserted=1, errors=1)))
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert summary.errors == 1
    # The next run re-lists the page. The floor also caps the end-of-run watermark, so no second update.
    assert store.cursors == [datetime(2026, 8, 1, 9, 4, 59, tzinfo=UTC)]

  async def test_an_unreadable_first_updated_at_holds_the_cursor_after_a_failed_page(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    # Math.min answers NaN for an unreadable operand, so neither the page nor the watermark moves past the failed rows.
    store.pages = [page(make_order(updatedAt="not-a-date"), make_order(legacyResourceId="1043", updatedAt="2026-08-02T08:00:00Z"))]
    monkeypatch.setattr(ingest, "upsert_webshop_orders", AsyncSpy(WebshopOrderUpsertResult(inserted=1, errors=1)))
    await sync_shopify_orders(store.session, await store.connect())
    assert store.cursors == []

  async def test_counts_an_unparseable_order_total_as_an_error_without_stalling_the_cursor(self, store: Store) -> None:
    store.pages = [page(make_order(totalPriceSet=money("not-a-number")))]
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert summary.errors == 1
    assert await store.orders() == []
    # Deliberate: a permanently corrupt total must not stall the feed (page cursor + end-of-run watermark both persist).
    assert len(store.cursors) == 2

  async def test_counts_an_unparseable_refund_amount_without_dropping_the_order_row(self, store: Store) -> None:
    store.pages = [page(make_order(refunds=[make_refund(totalRefundedSet=money("nope"))]))]
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert (summary.errors, summary.refunds_fetched) == (1, 1)
    assert [o["row_type"] for o in await store.orders()] == ["order"]

  async def test_advances_a_watermark_on_an_empty_first_run_so_quiet_stores_rotate_in_the_cron(self, store: Store) -> None:
    summary = await sync_shopify_orders(store.session, await store.connect())
    assert summary.fetched == 0
    [watermark] = store.cursors
    assert is_now(watermark)

  async def test_does_nothing_for_a_connection_without_credentials_or_not_active(self, store: Store) -> None:
    active = await store.connect()
    for overrides in ({"client_id_encrypted": None}, {"client_secret_encrypted": None}, {"status": "revoked"}):
      assert (await sync_shopify_orders(store.session, {**active, **overrides})).fetched == 0
    assert store.token.calls == []

  async def test_flips_the_connection_to_revoked_when_the_token_exchange_rejects_the_credentials(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    async def rejected(_credentials: Any) -> ShopifySession:
      raise Revoked

    monkeypatch.setattr(api_client, "create_shopify_session", rejected)
    connection = await store.connect()
    summary = await sync_shopify_orders(store.session, connection)
    assert summary.revoked is True
    stored = await store.connection(connection["id"])
    assert (stored["status"], stored["client_id_encrypted"], stored["client_secret_encrypted"]) == ("revoked", None, None)
    assert stored["error_message"] == "Butiken avvisade appens uppgifter. Anslut butiken igen."
    assert stored["disconnected_at"] is not None

  async def test_flips_the_connection_to_revoked_when_the_store_rejects_the_token_mid_run(self, store: Store) -> None:
    store.pages = [Revoked()]
    connection = await store.connect()
    assert (await sync_shopify_orders(store.session, connection)).revoked is True
    assert (await store.connection(connection["id"]))["status"] == "revoked"

  async def test_another_failure_is_raised_with_the_connection_untouched(self, store: Store) -> None:
    store.pages = [page(make_order(), more=True, cursor="cursor-1"), RuntimeError("Shopify API svarade 500")]
    connection = await store.connect()
    with pytest.raises(RuntimeError, match="500"):
      await sync_shopify_orders(store.session, connection)
    stored = await store.connection(connection["id"])
    # What the first page processed stays.
    assert (stored["status"], stored["last_order_synced_at"]) == ("active", "2026-08-01T09:05:00+00:00")
    assert len(await store.orders()) == 1

  async def test_stops_before_fetching_when_the_deadline_is_already_reached(self, store: Store) -> None:
    summary = await sync_shopify_orders(store.session, await store.connect(), None, time.time() * 1000 - 1)
    assert summary.deadline_reached is True
    assert store.asked == []

  async def test_stops_between_pages_on_deadline_with_the_processed_pages_cursored(self, store: Store) -> None:
    connection = await store.connect()
    store.delay = 0.3
    store.pages = [page(make_order(), more=True, cursor="cursor-1")]
    summary = await sync_shopify_orders(store.session, connection, None, time.time() * 1000 + 250)
    assert summary.deadline_reached is True
    # The fetched page was fully processed and cursored; page two never ran.
    assert len(store.asked) == len(store.cursors) == 1


class TestSyncWindow:
  CONNECTED_AT = "2026-09-09T10:00:00.000Z"

  def start(self, **overrides: Any) -> str:
    seeded = {"connected_at": self.CONNECTED_AT, "created_at": "2026-09-09T09:59:00.000Z", "last_order_synced_at": self.CONNECTED_AT}
    return resolve_window_start_iso(seeded | overrides)

  def test_starts_the_first_sync_at_the_connection_moment_not_a_day_earlier(self) -> None:
    # POST /connect seeds the cursor with connected_at; the 24 h overlap must not drag the window back into orders the user booked
    # from the bank.
    assert self.start() == self.CONNECTED_AT

  def test_keeps_the_24h_overlap_once_the_cursor_has_moved_past_the_connection(self) -> None:
    assert self.start(last_order_synced_at="2026-09-20T10:00:00.000Z") == "2026-09-19T10:00:00.000Z"

  def test_falls_back_to_the_connections_own_start_when_the_cursor_is_null(self) -> None:
    assert self.start(last_order_synced_at=None) == self.CONNECTED_AT
    assert self.start(last_order_synced_at=None, connected_at=None) == "2026-09-09T09:59:00.000Z"

  def test_honours_an_explicit_backfill_cursor_exactly(self) -> None:
    assert self.start(last_order_synced_at="2026-01-01T00:00:00.000Z") == "2026-01-01T00:00:00.000Z"
