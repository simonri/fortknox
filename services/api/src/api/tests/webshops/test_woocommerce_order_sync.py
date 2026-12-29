"""Port of src/extensions/general/woocommerce/__tests__/order-sync.test.ts.

The TS mocked Supabase and the ingest; here the connection is a real row and the synced orders land in webshop_orders. The store's
API is the double (woocommerce_store.py), and the ingest where a case needs it to fail."""

import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import DbResult
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.webshops.woocommerce_store import SkippedList, WooStore, item, make_order, make_refund, stored_entry, tax_line
from api.webshop_orders import ingest
from api.webshop_orders.types import WebshopOrderRemovalResult, WebshopOrderUpsert, WebshopOrderUpsertResult
from api.woocommerce.api_client import WooCommerceApiError
from api.woocommerce.order_sync import (
  WOOCOMMERCE_IMPORT_SOURCE,
  RefundVat,
  build_refund_vat_breakdown,
  build_vat_breakdown,
  extract_orgnr,
  map_order_to_webshop_row,
  map_refund_to_webshop_row,
  order_currency,
  order_imports,
  order_is_paid,
  order_removes,
  resolve_window_start_iso,
  sync_woocommerce_orders,
  woo_order_external_id,
  woo_refund_external_id,
  woo_store_scope,
)
from api.woocommerce.repository import WooCommerceRepository
from api.woocommerce.types import WooOrder
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

CONNECTION = {"id": "conn-1", "store_name": "Testbutiken", "currency": "SEK"}
MODIFIED = datetime(2026, 8, 1, 9, 5, tzinfo=UTC)
JUST_BELOW = datetime(2026, 8, 1, 9, 4, 59, tzinfo=UTC)
"""The cursor that makes the next run list make_order() again."""


def order_row(**overrides: Any) -> WebshopOrderUpsert:
  [mapped] = map_order_to_webshop_row(CONNECTION, "s", make_order(**overrides))
  return mapped


def refund_row(order: WooOrder | None = None, **refund: Any) -> WebshopOrderUpsert:
  [mapped] = map_refund_to_webshop_row(CONNECTION, "s", order or make_order(), make_refund(**refund))
  return mapped


class TestFrozenExternalIdFormats:
  """The exact persisted formats, shared between webshop_orders.external_id and the legacy transactions rows the cross-mark joins
  against. A failure here means every imported WooCommerce row is about to be orphaned AND the legacy overlap join broken: do not
  update the expectation without a coordinated backfill."""

  def test_order_id_format_is_frozen(self) -> None:
    assert woo_order_external_id("shop.example.se", 1042) == "woo_shop.example.se_order_1042"

  def test_refund_id_format_is_frozen(self) -> None:
    assert woo_refund_external_id("shop.example.se", 77) == "woo_shop.example.se_refund_77"

  def test_store_scope_strips_exactly_the_https_prefix_and_keeps_host_and_path(self) -> None:
    assert woo_store_scope("https://shop.example.se") == "shop.example.se"
    assert woo_store_scope("https://example.se/butik") == "example.se/butik"

  def test_legacy_import_source_is_frozen(self) -> None:
    assert WOOCOMMERCE_IMPORT_SOURCE == "woocommerce"


class TestOrderState:
  @pytest.mark.parametrize(
    ("overrides", "imports"),
    [
      ({}, True),
      ({"status": "pending", "date_paid_gmt": None}, True),
      ({"status": "refunded"}, True),
      ({"status": "trash"}, False),
      ({"status": "failed", "date_paid_gmt": None}, False),
    ],
  )
  def test_every_status_except_trash_and_failed_imports(self, overrides: dict[str, Any], imports: bool) -> None:
    assert order_imports(make_order(**overrides)) is imports

  @pytest.mark.parametrize(
    ("overrides", "removes"),
    [
      ({"status": "failed", "date_paid_gmt": None}, True),
      # A failed order that was at some point paid keeps its row: money moved.
      ({"status": "failed"}, False),
      ({"status": "trash", "date_paid_gmt": None}, False),
      ({}, False),
      ({"status": "cancelled"}, False),
    ],
  )
  def test_only_unpaid_failed_orders_trigger_removal_of_an_existing_row(self, overrides: dict[str, Any], removes: bool) -> None:
    assert order_removes(make_order(**overrides)) is removes

  def test_is_paid_follows_date_paid(self) -> None:
    assert order_is_paid(make_order()) is True
    assert order_is_paid(make_order(date_paid_gmt=None)) is False


class TestMapOrderToWebshopRow:
  def test_maps_the_full_booking_underlag(self) -> None:
    [mapped] = map_order_to_webshop_row(CONNECTION, "shop.example.se", make_order())
    assert mapped == {
      "platform": "woocommerce",
      "store_scope": "shop.example.se",
      "store_label": "Testbutiken",
      "connection_id": "conn-1",
      "row_type": "order",
      "parent_external_id": None,
      "external_id": "woo_shop.example.se_order_1042",
      "platform_order_id": "1042",
      "order_number": "1042",
      "status": "processing",
      "is_paid": True,
      "order_date": "2026-08-01",
      "paid_date": "2026-08-01",
      "currency": "SEK",
      "total": 1250,
      "total_tax": 250,
      "vat_breakdown": [{"rate": 25, "net": 1000, "tax": 250}],
      "line_items": [{"name": "Produkt A", "quantity": 2, "total": 1000, "total_tax": 250, "vat_rate": 25}],
      "customer_name": "Test Person",
      "customer_company": "Testbolaget AB",
      "customer_email": "kund@example.se",
      "customer_orgnr": None,
      "customer_country": None,
      "customer_address_line1": None,
      "customer_address_line2": None,
      "customer_postal_code": None,
      "customer_city": None,
      "payment_method": "stripe",
      "payment_method_title": "Kortbetalning",
      "gateway_reference": "pi_abc123",
      "refunded_total": 0,
    }

  def test_imports_unpaid_orders_with_is_paid_false_and_no_paid_date(self) -> None:
    mapped = order_row(status="pending", date_paid_gmt=None)
    assert (mapped["is_paid"], mapped["paid_date"], mapped["order_date"]) == (False, None, "2026-08-01")

  @pytest.mark.parametrize(
    ("created", "paid", "order_date", "paid_date"),
    [
      # _gmt timestamps carry no zone suffix; they are UTC whatever zone the server runs in. Winter time: 23:30 GMT on 31 October is
      # 00:30 on 1 November in Stockholm.
      ("2026-10-31T23:30:00", "2026-10-31T23:31:00", "2026-11-01", "2026-11-01"),
      # Summer time: 22:30 GMT on 31 August is 00:30 on 1 September.
      ("2026-08-31T22:30:00", "2026-08-31T22:31:00", "2026-09-01", "2026-09-01"),
      # 21:30 GMT is still 23:30 on 31 August there.
      ("2026-08-31T21:30:00", None, "2026-08-31", None),
    ],
  )
  def test_dates_an_order_on_the_swedish_day(self, created: str, paid: str | None, order_date: str, paid_date: str | None) -> None:
    mapped = order_row(date_created_gmt=created, date_paid_gmt=paid)
    assert (mapped["order_date"], mapped["paid_date"]) == (order_date, paid_date)

  def test_dates_a_refund_on_the_swedish_day_too(self) -> None:
    mapped = refund_row(date_created_gmt="2026-10-31T23:30:00")
    assert (mapped["order_date"], mapped["paid_date"]) == ("2026-11-01", "2026-11-01")

  # 100% coupon order: paid but zero money; importing it would strand an unbookable row (the engine refuses zero-sum entries).
  @pytest.mark.parametrize("overrides", [{"status": "trash"}, {"total": "not-a-number"}, {"total": "0.00"}])
  def test_skips_trashed_unparseable_total_and_zero_total_orders(self, overrides: dict[str, Any]) -> None:
    assert map_order_to_webshop_row(CONNECTION, "s", make_order(**overrides)) == []

  def test_captures_the_billing_country_uppercased(self) -> None:
    assert order_row(billing={"first_name": "A", "last_name": "B", "country": "dk"})["customer_country"] == "DK"

  def test_captures_the_billing_address_for_the_invoice_customer(self) -> None:
    fields = ("customer_address_line1", "customer_address_line2", "customer_postal_code", "customer_city")
    billing = {"first_name": "A", "address_1": " Storgatan 1 ", "address_2": "  ", "postcode": "111 22", "city": "Stockholm", "country": "SE"}
    mapped: Any = order_row(billing=billing)
    assert [mapped[f] for f in fields] == ["Storgatan 1", None, "111 22", "Stockholm"]
    # A store that withholds the address, or a plugin that sends it as something other than text, leaves the fields empty.
    mapped = order_row(billing={"first_name": "A", "postcode": 11122})
    assert [mapped[f] for f in fields] == [None] * 4

  def test_keeps_the_billing_address_off_refund_rows(self) -> None:
    mapped = refund_row(make_order(billing={"first_name": "A", "address_1": "Storgatan 1", "postcode": "111 22", "city": "Stockholm"}))
    assert "customer_address_line1" not in mapped
    assert "customer_city" not in mapped

  def test_snapshots_shipping_and_fee_lines_so_the_invoice_conversion_covers_the_total(self) -> None:
    shipping = {"method_title": "Postnord", "total": "80.00", "total_tax": "20.00", "taxes": [{"id": 3, "total": "20.00"}]}
    items = order_row(shipping_lines=[shipping], fee_lines=[item("Fakturaavgift", "25.00", "6.25", tax_id=3)])["line_items"]
    assert [i["name"] for i in items] == ["Produkt A", "Postnord", "Fakturaavgift"]
    assert [(i["total"], i["total_tax"], i["vat_rate"]) for i in items[1:]] == [(80, 20, 25), (25, 6.25, 25)]

  def test_sums_inline_refund_totals_into_refunded_total(self) -> None:
    assert order_row(refunds=[{"id": 77, "reason": "", "total": "-250.00"}])["refunded_total"] == 250


class TestOrderCurrency:
  @pytest.mark.parametrize(("raw", "iso"), [("SEK", "SEK"), ("sek", "SEK"), ("EUR", "EUR")])
  def test_keeps_an_iso_code_whatever_its_case(self, raw: str, iso: str) -> None:
    # A code other than the store's is kept as-is: multi-currency stores.
    assert order_row(currency=raw)["currency"] == iso

  def test_reads_the_html_encoded_store_currency_symbol_as_the_store_currency(self) -> None:
    # "&#107;&#114;" is "kr", the SEK symbol as WooCommerce stores it.
    assert order_row(currency="&#107;&#114;")["currency"] == "SEK"
    assert order_row(currency=" kr ")["currency"] == "SEK"
    assert refund_row(make_order(currency="&#107;&#114;"))["currency"] == "SEK"

  @pytest.mark.parametrize("currency", ["&euro;", "&#8364;", "€"])
  def test_refuses_a_symbol_that_is_not_the_store_currency(self, currency: str) -> None:
    order = make_order(currency=currency)
    assert order_currency(CONNECTION, order) is None
    assert map_order_to_webshop_row(CONNECTION, "s", order) == []
    assert map_refund_to_webshop_row(CONNECTION, "s", order, make_refund()) == []

  def test_refuses_a_symbol_when_the_store_currency_is_unknown_and_garbage_outright(self) -> None:
    assert order_currency({**CONNECTION, "currency": None}, make_order(currency="&#107;&#114;")) is None
    for garbage in ("", "XX", "ABC"):
      assert order_currency(CONNECTION, make_order(currency=garbage)) is None


class TestMapRefundToWebshopRow:
  def test_maps_a_refund_to_a_negative_row_parented_by_external_id_with_prorated_vat(self) -> None:
    [mapped] = map_refund_to_webshop_row(CONNECTION, "shop.example.se", make_order(), make_refund())
    assert (mapped["row_type"], mapped["parent_external_id"]) == ("refund", "woo_shop.example.se_order_1042")
    assert (mapped["external_id"], mapped["platform_order_id"]) == ("woo_shop.example.se_refund_77", "77")
    assert (mapped["order_number"], mapped["order_date"], mapped["is_paid"], mapped["status"]) == ("1042", "2026-08-03", True, "refund")
    # 250 of a 1250 order (net 1000 + moms 250): the reversal carries the sale's mix. A zero here would leave ruta 10 over-declared.
    assert (mapped["total"], mapped["total_tax"]) == (-250, -50)
    assert mapped["vat_breakdown"] == [{"rate": 25, "net": 200, "tax": 50}]

  def test_skips_zero_amount_refunds(self) -> None:
    assert map_refund_to_webshop_row(CONNECTION, "s", make_order(), make_refund(amount="0")) == []


class TestBuildRefundVatBreakdown:
  def test_prefers_the_refunds_own_line_allocation_over_proration(self) -> None:
    refund = make_refund(amount="125.00", line_items=[item("A", "-100.00", "-25.00", tax_id=3)])
    assert build_refund_vat_breakdown(make_order(), refund) == RefundVat([{"rate": 25, "net": 100, "tax": 25}], 25)  # type: ignore[typeddict-item]

  def test_prorates_a_mixed_rate_order_for_amount_only_refunds(self) -> None:
    order = make_order(
      total="1000.00",
      total_tax="160.00",
      line_items=[item("A", "500.00", "125.00", tax_id=3), item("B", "340.00", "35.00", tax_id=4)],
      tax_lines=[tax_line(3, 25, "125.00"), tax_line(4, 12, "35.00")],
    )
    vat = build_refund_vat_breakdown(order, make_refund(amount="500.00"))
    assert vat.breakdown == [{"rate": 25, "net": 250, "tax": 62.5}, {"rate": 12, "net": 170, "tax": 17.5}]
    assert vat.total_tax == 80

  def test_empty_when_the_order_itself_has_no_breakdown(self) -> None:
    assert build_refund_vat_breakdown(make_order(line_items=[], shipping_lines=[], tax_lines=[]), make_refund(amount="100.00")) == RefundVat([], 0)


class TestBuildVatBreakdown:
  def test_groups_line_and_shipping_taxes_per_rate(self) -> None:
    order = make_order(
      line_items=[item("A", "400.00", "100.00", tax_id=3), item("B", "100.00", "12.00", tax_id=4)],
      shipping_lines=[{"total": "49.00", "total_tax": "12.25", "taxes": [{"id": 3, "total": "12.25"}]}],
      tax_lines=[tax_line(3, 25, "112.25"), tax_line(4, 12, "12.00")],
    )
    assert build_vat_breakdown(order) == [{"rate": 25, "net": 449, "tax": 112.25}, {"rate": 12, "net": 100, "tax": 12}]

  def test_lands_untaxed_lines_in_the_zero_bucket(self) -> None:
    assert build_vat_breakdown(make_order(line_items=[item("A", "300.00", "0.00")], tax_lines=[], total_tax="0.00")) == [{"rate": 0, "net": 300, "tax": 0}]

  def test_infers_the_rate_from_the_ratio_when_tax_lines_are_missing(self) -> None:
    line = item("A", "400.00", "100.00")
    del line["taxes"]
    assert build_vat_breakdown(make_order(line_items=[line], tax_lines=[])) == [{"rate": 25, "net": 400, "tax": 100}]

  def test_empty_when_the_payload_has_no_line_data(self) -> None:
    assert build_vat_breakdown(make_order(line_items=[], shipping_lines=[], tax_lines=[])) == []

  def test_empty_for_tax_stripped_stores_whose_taxes_arrays_are_empty(self) -> None:
    # Hardened hosts serialize `taxes: []` on every line while hiding the amounts; treating that as tax data booked the whole VAT into
    # 3740.
    assert build_vat_breakdown(make_order(total="500.00", total_tax="100.00", line_items=[item("A", "400.00", "")], tax_lines=[])) == []

  def test_includes_fee_lines_so_their_vat_reaches_2611_instead_of_the_3740_residual(self) -> None:
    order = make_order(total="562.50", total_tax="112.50", fee_lines=[item("Fakturaavgift", "50.00", "12.50", tax_id=3)])
    assert build_vat_breakdown(order) == [{"rate": 25, "net": 1050, "tax": 262.5}]

  def test_keeps_discount_lines_signed(self) -> None:
    order = make_order(total="525.00", total_tax="125.00", line_items=[item("Produkt", "500.00", "125.00", tax_id=3), item("Presentkort", "-100.00", "0.00")])
    assert build_vat_breakdown(order) == [{"rate": 25, "net": 500, "tax": 125}, {"rate": 0, "net": -100, "tax": 0}]


class TestExtractOrgnr:
  def test_reads_an_orgnr_embedded_in_the_billing_company_field(self) -> None:
    assert extract_orgnr(make_order(billing={"company": "Testbolaget AB 556677-8899"})) == "556677-8899"

  def test_scans_meta_data_for_orgnr_ish_keys(self) -> None:
    order = make_order(
      billing={"company": "Testbolaget AB"}, meta_data=[{"key": "phone", "value": "0701234567"}, {"key": "_billing_org_nr", "value": "5566778899"}]
    )
    assert extract_orgnr(order) == "556677-8899"

  def test_none_when_nothing_matches(self) -> None:
    assert extract_orgnr(make_order()) is None
    bare = make_order()
    del bare["billing"], bare["meta_data"]
    assert extract_orgnr(bare) is None


@pytest.fixture
def store(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> WooStore:
  return WooStore(session, company, user, monkeypatch)


@pytest.fixture
def listed(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SkippedList:
  return SkippedList(session, company, user, monkeypatch)


def is_now(moment: datetime) -> bool:
  return abs((datetime.now(UTC) - moment).total_seconds()) < 60


@pytest.mark.asyncio
class TestSyncWooCommerceOrders:
  async def test_upserts_order_and_refund_rows_and_advances_the_cursor(self, store: WooStore) -> None:
    connection = await store.connect()
    store.pages = [[make_order(refunds=[{"id": 77, "reason": "Retur", "total": "-250.00"}])]]
    store.refunds = {1042: [make_refund()]}
    summary = await sync_woocommerce_orders(store.session, connection)
    assert summary.to_wire() == {
      "fetched": 1,
      "refundsFetched": 1,
      "inserted": 2,
      "updated": 0,
      "unchanged": 0,
      "removed": 0,
      "frozenFlagged": 0,
      "crossMarked": 0,
      "unknownCurrency": 0,
      "errors": 0,
    }
    [order, refund] = await store.orders()
    assert (order["external_id"], order["user_id"]) == ("woo_shop.example.se_order_1042", store.user.id)
    assert (refund["external_id"], refund["parent_order_id"]) == ("woo_shop.example.se_refund_77", order["id"])
    assert (order["total"], order["refunded_total"], refund["total"], refund["total_tax"]) == (1250, 250, -250, -50)

    # Cursor persisted from the page's max date_modified_gmt, branded UTC, and any stale error_message is cleared on progress. The
    # window listed to its empty page then advances the watermark to the run start.
    [paged, watermark] = store.cursors
    assert paged == MODIFIED
    assert is_now(watermark)
    stored = await store.connection(connection["id"])
    assert stored["error_message"] is None
    assert datetime.fromisoformat(stored["last_order_synced_at"]) == watermark == datetime.fromisoformat(connection["last_order_synced_at"])
    # Cursor pagination: modified_after advanced to the last row's timestamp, page reset to 1, terminated by the empty page.
    assert store.asked == [("2026-07-01T00:00:00.000Z", 1), ("2026-08-01T09:05:00.000Z", 1)]

  async def test_a_repeated_run_changes_nothing(self, store: WooStore) -> None:
    connection = await store.connect()
    order = make_order(refunds=[{"id": 77, "reason": "", "total": "-250.00"}], fee_lines=[item("Avgift", "0.10", "0.03", tax_id=3)])
    store.pages, store.refunds = [[order], [], [order]], {1042: [make_refund()]}
    await sync_woocommerce_orders(store.session, connection)
    summary = await sync_woocommerce_orders(store.session, connection)
    assert (summary.inserted, summary.updated, summary.unchanged) == (0, 0, 2)

  async def test_imports_unpaid_orders_without_fetching_refunds_for_them(self, store: WooStore) -> None:
    store.pages = [[make_order(status="pending", date_paid_gmt=None, refunds=[])]]
    await sync_woocommerce_orders(store.session, await store.connect())
    assert store.refunds_asked == []
    assert [o["is_paid"] for o in await store.orders()] == [False]

  async def test_removes_the_existing_row_of_a_failed_order_instead_of_importing_it(self, store: WooStore) -> None:
    connection = await store.connect()
    store.pages = [[make_order(status="pending", date_paid_gmt=None)]]
    await sync_woocommerce_orders(store.session, connection)
    assert len(await store.orders()) == 1
    # A stray refunds stub must not trigger a refund fetch for a non-importing order.
    failed = make_order(status="failed", date_paid_gmt=None, refunds=[{"id": 9, "reason": "", "total": "-100.00"}])
    store.pages, store.cursors = [[failed]], []
    connection = await store.connection(connection["id"]) | {"last_order_synced_at": None}
    summary = await sync_woocommerce_orders(store.session, connection)
    assert (summary.fetched, summary.inserted, summary.removed, summary.errors) == (1, 0, 1, 0)
    assert await store.orders() == []
    assert store.refunds_asked == []
    # The removal is complete work: the cursor advances normally.
    assert len(store.cursors) == 2
    assert store.cursors[0] == MODIFIED

  async def test_neither_imports_nor_removes_a_paid_order_the_store_reports_as_failed(self, store: WooStore) -> None:
    connection = await store.connect()
    store.pages = [[make_order()], [], [make_order(status="failed")]]
    await sync_woocommerce_orders(store.session, connection)
    summary = await sync_woocommerce_orders(store.session, connection)
    assert (summary.fetched, summary.inserted, summary.updated, summary.removed, summary.errors) == (1, 0, 0, 0, 0)
    assert [o["status"] for o in await store.orders()] == ["processing"]

  async def test_holds_the_cursor_below_a_page_whose_removal_reported_errors(self, store: WooStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.pages = [[make_order(status="failed", date_paid_gmt=None)]]
    monkeypatch.setattr(ingest, "remove_webshop_orders", AsyncSpy(WebshopOrderRemovalResult(errors=1)))
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert summary.errors == 1
    assert store.cursors == [JUST_BELOW]

  async def test_holds_the_cursor_below_an_order_whose_refund_fetch_failed(self, store: WooStore) -> None:
    store.pages = [[make_order(refunds=[{"id": 77, "reason": "", "total": "-250.00"}])]]
    store.refunds = {1042: RuntimeError("502 from host")}
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert (summary.errors, summary.inserted) == (1, 1)
    # date_modified 09:05:00 minus 1s: the next run re-lists this order.
    assert store.cursors == [JUST_BELOW]

  async def test_holds_the_cursor_below_a_page_whose_upsert_reported_errors(self, store: WooStore, monkeypatch: pytest.MonkeyPatch) -> None:
    # Two orders so the assertion distinguishes "first date_modified minus 1s" (the floor rule) from the last one's.
    store.pages = [[make_order(), make_order(id=1043, date_modified_gmt="2026-08-02T08:00:00")]]
    monkeypatch.setattr(ingest, "upsert_webshop_orders", AsyncSpy(WebshopOrderUpsertResult(errors=1)))
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert summary.errors == 1
    assert store.cursors == [JUST_BELOW]

  async def test_moves_a_quiet_stores_cursor_to_the_run_start(self, store: WooStore) -> None:
    # Without it the store keeps its old cursor and the front of the cron's oldest-cursor-first candidates, re-listing the same window
    # every night.
    summary = await sync_woocommerce_orders(store.session, await store.connect(last_order_synced_at=datetime(2026, 7, 1, tzinfo=UTC)))
    assert summary.fetched == 0
    [watermark] = store.cursors
    assert is_now(watermark)

  async def test_leaves_the_watermark_alone_when_the_time_budget_stops_the_run(self, store: WooStore) -> None:
    summary = await sync_woocommerce_orders(store.session, await store.connect(), None, time.time() * 1000 - 1)
    assert summary.deadline_reached is True
    assert store.cursors == []

  async def test_pages_through_a_full_same_timestamp_tie_by_offset_then_resumes_cursor_pagination(self, store: WooStore) -> None:
    tie = [make_order(id=i + 1, number=str(i + 1)) for i in range(100)]
    store.pages = [tie, [make_order(id=500, number="500", date_modified_gmt="2026-08-01T10:00:00")]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert (summary.fetched, summary.inserted) == (101, 101)
    # Full page, all one timestamp: same cursor, next offset page. Progress within the tie page: cursor moves, offset resets.
    assert store.asked == [("2026-07-01T00:00:00.000Z", 1), ("2026-07-01T00:00:00.000Z", 2), ("2026-08-01T10:00:00.000Z", 1)]

  async def test_counts_an_unparseable_order_total_as_an_error_without_stalling_the_cursor(self, store: WooStore) -> None:
    store.pages = [[make_order(total="not-a-number")]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert summary.errors == 1
    assert await store.orders() == []
    # Deliberate: a permanently corrupt total must not stall the feed.
    assert len(store.cursors) == 2

  async def test_stores_the_store_currency_for_an_order_carrying_the_encoded_symbol(self, store: WooStore) -> None:
    store.pages = [[make_order(currency="&#107;&#114;")]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert summary.unknown_currency == 0
    assert [o["currency"] for o in await store.orders()] == ["SEK"]

  async def test_skips_an_order_whose_currency_cannot_be_known_with_its_refunds(self, store: WooStore) -> None:
    store.pages = [[make_order(currency="&euro;", refunds=[{"id": 77, "reason": "", "total": "-250.00"}])]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert (summary.fetched, summary.unknown_currency, summary.errors) == (1, 1, 0)
    assert await store.orders() == []
    assert store.refunds_asked == []
    # Syncing again cannot fix the store's data; the feed moves on.
    assert len(store.cursors) == 2

  async def test_records_a_skipped_order_durably_with_what_the_panel_needs(self, store: WooStore, listed: SkippedList) -> None:
    store.pages = [[make_order(id=7, number="W-7", currency="&euro;")]]
    await sync_woocommerce_orders(store.session, await store.connect())
    [entry] = await listed.orders() or []
    assert (entry["order_id"], entry["order_number"], entry["order_date"], entry["currency"]) == (7, "W-7", "2026-08-01", "&euro;")
    assert entry["first_seen_at"] == entry["last_seen_at"]

  async def test_keeps_one_entry_per_order_across_runs_and_keeps_its_first_sighting(self, store: WooStore, listed: SkippedList) -> None:
    connection = await store.connect()
    await listed.store(stored_entry(7))
    store.pages = [[make_order(id=7, currency="&euro;"), make_order(id=8, currency="??")]]
    await sync_woocommerce_orders(store.session, connection)
    entries = await listed.orders() or []
    assert [e["order_id"] for e in entries] == [7, 8]
    assert (entries[0]["first_seen_at"], entries[0]["currency"]) == ("2026-07-15T00:00:00.000Z", "&euro;")
    assert entries[0]["last_seen_at"] > entries[0]["first_seen_at"]

  async def test_removes_an_order_from_the_skipped_list_once_a_later_sync_imports_it(self, store: WooStore, listed: SkippedList) -> None:
    connection = await store.connect()
    broken = [make_order(id=7, currency="&euro;"), make_order(id=8, currency="??")]
    # The store fixes order 7 first, then order 8: the row is then removed, not left as an empty list.
    store.pages = [broken, [], [make_order(id=7), broken[1]], [], [make_order(id=8)]]
    await sync_woocommerce_orders(store.session, connection)
    assert await listed.ids() == [7, 8]
    await sync_woocommerce_orders(store.session, connection)
    assert await listed.ids() == [8]
    await sync_woocommerce_orders(store.session, connection)
    assert await listed.orders() is None

  async def test_removes_an_order_the_store_no_longer_imports_from_the_skipped_list(self, store: WooStore, listed: SkippedList) -> None:
    await listed.store(stored_entry(7), stored_entry(8))
    store.pages = [[make_order(id=7, currency="&euro;", status="failed", date_paid_gmt=None)]]
    await sync_woocommerce_orders(store.session, await store.connect())
    assert await listed.ids() == [8]

  async def test_keeps_a_listed_order_while_its_upsert_reports_errors(self, store: WooStore, listed: SkippedList, monkeypatch: pytest.MonkeyPatch) -> None:
    await listed.store(stored_entry(7))
    store.pages = [[make_order(id=7)]]
    monkeypatch.setattr(ingest, "upsert_webshop_orders", AsyncSpy(WebshopOrderUpsertResult(errors=1)))
    await sync_woocommerce_orders(store.session, await store.connect())
    assert await listed.ids() == [7]

  async def test_holds_the_cursor_below_a_skipped_order_when_the_list_cannot_be_written(self, store: WooStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(WooCommerceRepository, "insert_skipped_orders", AsyncSpy(DbResult([], DBAPIError("INSERT", None, Exception("boom")))))
    store.pages = [[make_order(id=7, currency="&euro;")]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert (summary.unknown_currency, summary.errors) == (1, 1)
    # The cursor never passes the order, so the next run sees it again.
    assert store.cursors == [JUST_BELOW]

  async def test_merges_with_a_concurrent_run_instead_of_dropping_the_entry_it_added(self, store: WooStore, listed: SkippedList) -> None:
    # Another run of the same store lands its entry between this run's read and write, once.
    listed.then_store(stored_entry(99))
    store.pages = [[make_order(id=7, currency="&euro;")]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert summary.errors == 0
    assert sorted(await listed.ids()) == [7, 99]

  async def test_does_not_resurrect_an_entry_a_concurrent_run_removed(self, store: WooStore, listed: SkippedList) -> None:
    await listed.store(stored_entry(5), stored_entry(6))
    # The other run imported order 5 after this run read the list.
    listed.then_store(stored_entry(6))
    store.pages = [[make_order(id=7, currency="&euro;")]]
    await sync_woocommerce_orders(store.session, await store.connect())
    assert sorted(await listed.ids()) == [6, 7]

  async def test_holds_the_cursor_below_a_skipped_order_when_the_list_stays_contended(self, store: WooStore, listed: SkippedList) -> None:
    await listed.store(stored_entry(5))
    # Every write loses the race: the row moves on each time.
    for n in range(10):
      listed.then_store(stored_entry(5), stored_entry(100 + n))
    store.pages = [[make_order(id=7, currency="&euro;")]]
    summary = await sync_woocommerce_orders(store.session, await store.connect())
    assert (summary.unknown_currency, summary.errors) == (1, 1)
    assert 7 not in await listed.ids()
    assert store.cursors == [JUST_BELOW]

  async def test_does_nothing_for_a_connection_without_credentials_or_not_active(self, store: WooStore) -> None:
    active = await store.connect()
    for overrides in ({"consumer_key_encrypted": None}, {"consumer_secret_encrypted": None}, {"status": "revoked"}):
      assert (await sync_woocommerce_orders(store.session, {**active, **overrides})).fetched == 0
    assert store.asked == []

  async def test_flips_the_connection_to_revoked_when_the_store_rejects_the_credentials(self, store: WooStore) -> None:
    store.pages = [WooCommerceApiError("WooCommerce API 401", 401, "woocommerce_rest_cannot_view")]
    connection = await store.connect()
    summary = await sync_woocommerce_orders(store.session, connection)
    assert summary.to_wire()["revoked"] is True
    stored = await store.connection(connection["id"])
    assert (stored["status"], stored["consumer_key_encrypted"], stored["consumer_secret_encrypted"]) == ("revoked", None, None)
    assert stored["error_message"] == "Butiken avvisade API-nyckeln. Anslut butiken igen."
    assert stored["disconnected_at"] is not None

  async def test_another_failure_is_raised_with_the_processed_pages_kept(self, store: WooStore) -> None:
    store.pages = [[make_order()], WooCommerceApiError("WooCommerce API 500", 500)]
    connection = await store.connect()
    with pytest.raises(WooCommerceApiError, match="500"):
      await sync_woocommerce_orders(store.session, connection)
    stored = await store.connection(connection["id"])
    assert (stored["status"], datetime.fromisoformat(stored["last_order_synced_at"])) == ("active", MODIFIED)
    assert len(await store.orders()) == 1

  async def test_stops_before_fetching_when_the_deadline_is_already_reached(self, store: WooStore) -> None:
    summary = await sync_woocommerce_orders(store.session, await store.connect(), None, time.time() * 1000 - 1)
    assert summary.to_wire()["deadlineReached"] is True
    assert store.asked == []

  async def test_skips_remaining_refund_fetches_on_deadline_and_holds_the_cursor_for_them(self, store: WooStore) -> None:
    connection = await store.connect()
    # The list call itself consumes the whole budget: the deadline is alive at the loop check and expired by the refund loop.
    store.delay = 0.3
    store.pages = [[make_order(refunds=[{"id": 77, "reason": "", "total": "-1.00"}])]]
    summary = await sync_woocommerce_orders(store.session, connection, None, time.time() * 1000 + 250)
    assert summary.deadline_reached is True
    assert (store.refunds_asked, len(store.asked)) == ([], 1)
    assert store.cursors == [JUST_BELOW]


class TestSyncWindow:
  CONNECTED_AT = "2026-09-09T10:00:00.000Z"

  def start(self, **overrides: Any) -> str:
    seeded = {"connected_at": self.CONNECTED_AT, "created_at": "2026-09-09T09:59:00.000Z", "last_order_synced_at": self.CONNECTED_AT}
    return resolve_window_start_iso(seeded | overrides)

  def test_starts_the_first_sync_at_the_connection_moment_not_a_day_earlier(self) -> None:
    # Activation seeds the cursor with connected_at; the 24 h overlap must not drag the window back into orders the user booked from
    # the bank.
    assert self.start() == self.CONNECTED_AT

  def test_keeps_the_24h_overlap_once_the_cursor_has_moved_past_the_connection(self) -> None:
    assert self.start(last_order_synced_at="2026-09-20T10:00:00.000Z") == "2026-09-19T10:00:00.000Z"

  def test_falls_back_to_the_connections_own_start_when_the_cursor_is_null(self) -> None:
    assert self.start(last_order_synced_at=None) == self.CONNECTED_AT
    assert self.start(last_order_synced_at=None, connected_at=None) == "2026-09-09T09:59:00.000Z"

  def test_honours_an_explicit_backfill_cursor_exactly(self) -> None:
    assert self.start(last_order_synced_at="2026-01-01T00:00:00.000Z") == "2026-01-01T00:00:00.000Z"
