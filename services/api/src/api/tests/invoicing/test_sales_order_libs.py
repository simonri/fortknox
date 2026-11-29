"""The pure kundorder lib tests (invoicing.api.14):

- src/lib/sales-orders/__tests__/lines.test.ts (9): normalize_sales_order_lines.
- src/lib/sales-orders/__tests__/progress.test.ts (22): round_qty, qty_greater, the progress axes and
  with_invoiced_quantities, in the TS's doubles.
- src/lib/sales-orders/__tests__/result.test.ts (8): code_from_pg_error, fail and fail_db. The TS handed plain
  `{ message, code }` objects; here they are objects with those attributes, the shape the code reads.
- the pickLines (13) and deliveryDateFor (4) blocks of create-invoice-from-order.test.ts.
"""

import math
from types import SimpleNamespace

from api.sales_orders.create_invoice import PickedLine, delivery_date_for, pick_lines
from api.sales_orders.lines import normalize_sales_order_lines
from api.sales_orders.progress import QTY_DECIMALS, QTY_EPSILON, delivery_progress, invoicing_progress, qty_greater, round_qty, with_invoiced_quantities
from api.sales_orders.result import code_from_pg_error, fail, fail_db
from api.tests.invoicing.sales_order_fixtures import IDS, make_sales_order, make_sales_order_item

SWEDISH = {"customer_type": "swedish_business", "vat_number_validated": False}
EU_VALIDATED = {"customer_type": "eu_business", "vat_number_validated": True}


# ── lines.test.ts ────────────────────────────────────────────────────────────────────────────────────────────────


class TestNormalizeSalesOrderLines:
  def test_computes_ore_exact_totals_with_a_percentage_discount_and_mixed_vat_rates(self) -> None:
    result = normalize_sales_order_lines(
      [
        # gross 299.97, discount 30.00 (29.997 rounded), net 269.97, VAT 67.49 (67.4925 rounded)
        {"description": "Konsulttimme", "quantity": 3, "unit": "h", "unit_price": 99.99, "discount_percent": 10, "vat_rate": 25},
        # net 100, VAT 12
        {"description": "Bok", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 12},
        # net 66.66, VAT 4.00 (3.9996 rounded)
        {"description": "Tidning", "quantity": 2, "unit": "st", "unit_price": 33.33, "vat_rate": 6},
      ],
      SWEDISH,
    )
    assert result.ok
    assert [r["line_total"] for r in result.rows] == [269.97, 100, 66.66]
    assert result.rows[0]["discount_percent"] == 10
    assert [r["vat_rate"] for r in result.rows] == [25, 12, 6]
    assert result.totals == {"subtotal": 436.63, "vat_amount": 83.49, "total": 520.12}

  def test_accumulates_many_small_lines_without_floating_point_drift(self) -> None:
    items = [{"description": f"Rad {i + 1}", "quantity": 1, "unit": "st", "unit_price": 0.1, "vat_rate": 25} for i in range(10)]
    result = normalize_sales_order_lines(items, SWEDISH)
    assert result.ok
    assert result.totals["subtotal"] == 1
    # Per-line VAT is 0.025 -> 0.03 (rounded per line, like the invoice builder).
    assert result.totals["vat_amount"] == 0.3
    assert result.totals["total"] == 1.3

  def test_normalises_text_rows_to_zero_and_excludes_them_from_the_totals(self) -> None:
    result = normalize_sales_order_lines(
      [
        {"line_type": "text", "description": "Leverans vecka 36", "quantity": 5, "unit": "st", "unit_price": 1000, "vat_rate": 25},
        {"description": "Vara", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 25},
      ],
      SWEDISH,
    )
    assert result.ok
    expected = {
      "sort_order": 0,
      "line_type": "text",
      "description": "Leverans vecka 36",
      "quantity": 0,
      "unit": "",
      "unit_price": 0,
      "discount_percent": 0,
      "vat_rate": 0,
      "line_total": 0,
      "article_id": None,
      "revenue_account": None,
      "dimensions": {},
    }
    assert {k: result.rows[0][k] for k in expected} == expected
    assert result.rows[1]["sort_order"] == 1
    assert result.totals == {"subtotal": 100, "vat_amount": 25, "total": 125}

  def test_keeps_line_ids_article_revenue_account_and_dimensions_on_product_rows(self) -> None:
    result = normalize_sales_order_lines(
      [
        {
          "id": "d1000000-0000-4000-8000-000000000001",
          "description": "Licens",
          "quantity": 2,
          "unit": "st",
          "unit_price": 500,
          "vat_rate": 25,
          "article_id": "b1000000-0000-4000-8000-000000000001",
          "revenue_account": "3011",
          "dimensions": {"project": "P1"},
        }
      ],
      SWEDISH,
    )
    assert result.ok
    row = result.rows[0]
    assert (row["id"], row["article_id"], row["revenue_account"], row["dimensions"], row["line_total"]) == (
      "d1000000-0000-4000-8000-000000000001",
      "b1000000-0000-4000-8000-000000000001",
      "3011",
      {"project": "P1"},
      1000,
    )

  def test_refuses_a_vat_rate_the_customer_type_does_not_permit_validated_eu_business(self) -> None:
    result = normalize_sales_order_lines(
      [
        {"description": "Konsult", "quantity": 1, "unit": "h", "unit_price": 1000, "vat_rate": 0},
        {"description": "Udda sats", "quantity": 1, "unit": "h", "unit_price": 1000, "vat_rate": 20},
      ],
      EU_VALIDATED,
    )
    assert not result.ok
    assert result.code == "INVOICE_CREATE_VAT_RULE_VIOLATION"
    assert result.details is not None
    assert (result.details["attemptedRate"], result.details["customerType"], result.details["line"]) == (20, "eu_business", 1)
    # 0 % reverse charge plus the taxed-where-performed Swedish rates.
    assert {0, 25, 12, 6} <= set(result.details["allowedRates"])
    assert 20 not in result.details["allowedRates"]

  def test_refuses_a_non_swedish_vat_rate_for_a_domestic_customer(self) -> None:
    result = normalize_sales_order_lines([{"description": "Konsult", "quantity": 1, "unit": "h", "unit_price": 1000, "vat_rate": 20}], SWEDISH)
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_VAT_RULE_VIOLATION")

  def test_defaults_a_line_without_vat_rate_to_the_customer_rule_0_percent_reverse_charge_for_validated_eu(self) -> None:
    result = normalize_sales_order_lines([{"description": "Konsult", "quantity": 4, "unit": "h", "unit_price": 250}], EU_VALIDATED)
    assert result.ok
    assert result.rows[0]["vat_rate"] == 0
    assert result.totals == {"subtotal": 1000, "vat_amount": 0, "total": 1000}

  def test_defaults_a_line_without_vat_rate_to_25_percent_for_a_domestic_customer(self) -> None:
    result = normalize_sales_order_lines([{"description": "Konsult", "quantity": 1, "unit": "h", "unit_price": 100}], SWEDISH)
    assert result.ok
    assert result.rows[0]["vat_rate"] == 25
    assert result.totals["vat_amount"] == 25

  def test_returns_empty_rows_and_zero_totals_for_no_items(self) -> None:
    result = normalize_sales_order_lines([], SWEDISH)
    assert (result.ok, result.rows, result.totals) == (True, [], {"subtotal": 0, "vat_amount": 0, "total": 0})


# ── progress.test.ts ─────────────────────────────────────────────────────────────────────────────────────────────


class TestRoundQty:
  def test_rounds_to_6_decimals_postgres_numeric_precision_for_quantities(self) -> None:
    assert QTY_DECIMALS == 6
    assert round_qty(1.23456789) == 1.234568
    assert round_qty(1.2345644) == 1.234564
    assert round_qty(3) == 3

  def test_collapses_double_drift_onto_the_exact_decimal_value(self) -> None:
    assert 7.5 - 6.9 != 0.6
    assert round_qty(7.5 - 6.9) == 0.6
    assert round_qty(0.3 - 0.2) == 0.1
    assert round_qty(0.1 + 0.2) == 0.3

  def test_returns_a_plain_0_for_zero_never_negative_zero(self) -> None:
    assert math.copysign(1, round_qty(0)) == 1
    assert math.copysign(1, round_qty(-0.0)) == 1

  def test_handles_negative_quantities_symmetrically(self) -> None:
    assert round_qty(-0.6000000000000001) == -0.6
    assert round_qty(-1.2345678) == -1.234568


class TestQtyGreater:
  def test_is_half_a_quantity_unit_of_tolerance(self) -> None:
    assert QTY_EPSILON == 0.0000005

  def test_ignores_float_drift_below_quantity_precision(self) -> None:
    assert qty_greater(0.1 + 0.2, 0.3) is False
    assert qty_greater(0.6, 7.5 - 6.9) is False
    assert qty_greater(5, 5) is False
    assert qty_greater(4.9999999, 5) is False

  def test_detects_a_real_difference_at_or_above_one_quantity_unit(self) -> None:
    assert qty_greater(5.000001, 5) is True
    assert qty_greater(5.1, 5) is True
    assert qty_greater(9, 8) is True
    assert qty_greater(8, 9) is False


def item(**overrides: object) -> dict[str, object]:
  return make_sales_order_item(**overrides)


class TestDeliveryProgress:
  def test_is_none_when_no_line_has_been_delivered(self) -> None:
    items = [item(id=IDS["item1"], quantity=10, delivered_qty=0), item(id=IDS["item2"], quantity=5, delivered_qty=0)]
    assert delivery_progress(items) == "none"

  def test_is_partial_when_some_quantity_is_delivered_but_not_everything(self) -> None:
    items = [item(id=IDS["item1"], quantity=10, delivered_qty=10), item(id=IDS["item2"], quantity=5, delivered_qty=0)]
    assert delivery_progress(items) == "partial"

  def test_is_partial_when_a_single_line_is_half_delivered(self) -> None:
    assert delivery_progress([item(quantity=10, delivered_qty=4)]) == "partial"

  def test_is_full_when_every_product_line_is_delivered_in_full(self) -> None:
    items = [item(id=IDS["item1"], quantity=10, delivered_qty=10), item(id=IDS["item2"], quantity=5, delivered_qty=5)]
    assert delivery_progress(items) == "full"

  def test_ignores_text_rows_and_zero_quantity_rows(self) -> None:
    items = [
      item(id=IDS["item1"], line_type="text", quantity=0, delivered_qty=0),
      item(id=IDS["item2"], quantity=0, delivered_qty=0),
      item(id=IDS["item3"], quantity=2, delivered_qty=2),
    ]
    assert delivery_progress(items) == "full"

  def test_is_none_for_an_order_with_only_text_rows_or_no_lines(self) -> None:
    assert delivery_progress([]) == "none"
    assert delivery_progress([item(line_type="text", quantity=0)]) == "none"


class TestInvoicingProgress:
  def test_treats_a_missing_invoiced_qty_as_zero(self) -> None:
    assert invoicing_progress([item(quantity=10)]) == "none"

  def test_reports_none_partial_full_from_invoiced_qty(self) -> None:
    assert invoicing_progress([item(id=IDS["item1"], quantity=10, invoiced_qty=0), item(id=IDS["item2"], quantity=5, invoiced_qty=0)]) == "none"
    assert invoicing_progress([item(id=IDS["item1"], quantity=10, invoiced_qty=3), item(id=IDS["item2"], quantity=5, invoiced_qty=5)]) == "partial"
    assert invoicing_progress([item(id=IDS["item1"], quantity=10, invoiced_qty=10), item(id=IDS["item2"], quantity=5, invoiced_qty=5)]) == "full"

  def test_is_independent_of_delivery(self) -> None:
    items = [item(quantity=10, delivered_qty=10, invoiced_qty=0)]
    assert delivery_progress(items) == "full"
    assert invoicing_progress(items) == "none"


class TestWithInvoicedQuantities:
  def test_attaches_invoiced_qty_and_remaining_qty_from_the_rpc_map(self) -> None:
    decorated = with_invoiced_quantities([item(id=IDS["item1"], quantity=10), item(id=IDS["item2"], quantity=5)], {IDS["item1"]: 4})
    assert (decorated[0]["invoiced_qty"], decorated[0]["remaining_qty"]) == (4, 6)
    # Not in the map: nothing invoiced yet.
    assert (decorated[1]["invoiced_qty"], decorated[1]["remaining_qty"]) == (0, 5)

  def test_never_reports_a_negative_remaining_qty_when_more_was_invoiced_than_ordered(self) -> None:
    decorated = with_invoiced_quantities([item(id=IDS["item1"], quantity=3)], {IDS["item1"]: 7})
    assert decorated[0]["invoiced_qty"] == 7
    assert decorated[0]["remaining_qty"] == 0

  def test_does_not_mutate_the_input_items(self) -> None:
    line = item(id=IDS["item1"], quantity=3)
    with_invoiced_quantities([line], {IDS["item1"]: 1})
    assert "invoiced_qty" not in line
    assert "remaining_qty" not in line

  def test_reports_an_exact_remaining_qty_for_fractional_quantities(self) -> None:
    decorated = with_invoiced_quantities(
      [item(id=IDS["item1"], quantity=7.5), item(id=IDS["item2"], quantity=0.3)],
      {IDS["item1"]: 6.9, IDS["item2"]: 0.2},
    )
    # Raw doubles give 0.5999999999999996 and 0.09999999999999998, which the DB refuses as "0.6 > remaining".
    assert decorated[0]["remaining_qty"] == 0.6
    assert decorated[1]["remaining_qty"] == 0.1
    assert decorated[0]["invoiced_qty"] == 6.9
    assert decorated[1]["invoiced_qty"] == 0.2

  def test_rounds_the_invoiced_quantity_coming_from_the_rpc_to_quantity_precision(self) -> None:
    decorated = with_invoiced_quantities([item(id=IDS["item1"], quantity=10)], {IDS["item1"]: 2.0000000004})
    assert decorated[0]["invoiced_qty"] == 2
    assert decorated[0]["remaining_qty"] == 8

  def test_counts_a_line_as_fully_invoiced_when_the_float_remainder_is_below_quantity_precision(self) -> None:
    items = with_invoiced_quantities([item(id=IDS["item1"], quantity=0.3)], {IDS["item1"]: 0.1 + 0.2})
    assert items[0]["remaining_qty"] == 0
    assert invoicing_progress(items) == "full"


# ── result.test.ts ───────────────────────────────────────────────────────────────────────────────────────────────


def pg(message: str, code: str | None = None) -> SimpleNamespace:
  return SimpleNamespace(message=message, code=code)


class TestCodeFromPgError:
  def test_maps_the_trigger_raised_sales_order_prefixes(self) -> None:
    assert code_from_pg_error(pg("SALES_ORDER_OVER_INVOICED: line d1 would exceed ordered quantity")) == "SALES_ORDER_OVER_INVOICED"
    assert code_from_pg_error(pg("SALES_ORDER_QUANTITY_BELOW_INVOICED: line d1 has 4 invoiced")) == "SALES_ORDER_QUANTITY_BELOW_INVOICED"
    assert code_from_pg_error(pg("SALES_ORDER_ITEM_NOT_FOUND: d1")) == "SALES_ORDER_LINE_NOT_FOUND"

  def test_maps_the_delivered_within_ordered_check_constraint(self) -> None:
    message = 'new row for relation "sales_order_items" violates check constraint "sales_order_items_delivered_within_ordered"'
    assert code_from_pg_error(pg(message)) == "SALES_ORDER_OVER_DELIVERED"

  def test_maps_the_restrict_fk_from_invoice_items_onto_sales_order_line_locked(self) -> None:
    message = 'update or delete on table "sales_order_items" violates foreign key constraint "invoice_items_sales_order_item_id_fkey" on table "invoice_items"'
    assert code_from_pg_error(pg(message, "23503")) == "SALES_ORDER_LINE_LOCKED"

  def test_maps_the_restrict_fk_from_invoices_onto_sales_order_has_invoices(self) -> None:
    message = 'update or delete on table "sales_orders" violates foreign key constraint "invoices_sales_order_id_fkey" on table "invoices"'
    assert code_from_pg_error(pg(message, "23503")) == "SALES_ORDER_HAS_INVOICES"

  def test_maps_the_one_live_order_per_source_index_and_the_quote_source_guard(self) -> None:
    assert (
      code_from_pg_error(pg('duplicate key value violates unique constraint "uq_sales_orders_one_live_per_source"', "23505"))
      == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"
    )
    assert code_from_pg_error(pg("INVOICE_QUOTE_ALREADY_INVOICED: quote q-1 has a live converted invoice", "P0001")) == "INVOICE_QUOTE_ALREADY_INVOICED"

  def test_returns_none_for_anything_else_the_raw_error_is_surfaced_instead(self) -> None:
    assert code_from_pg_error(pg('null value in column "description"', "23502")) is None
    assert code_from_pg_error(Exception("connection reset")) is None
    assert code_from_pg_error(None) is None
    assert code_from_pg_error("SALES_ORDER_OVER_INVOICED") is None


class TestFail:
  def test_omits_details_when_none_are_given(self) -> None:
    bare = fail("SALES_ORDER_NOT_FOUND")
    assert (bare.ok, bare.code, bare.details, bare.db_error) == (False, "SALES_ORDER_NOT_FOUND", None, None)
    detailed = fail("SALES_ORDER_LINE_NOT_FOUND", {"sales_order_item_id": "x"})
    assert (detailed.ok, detailed.code, detailed.details) == (False, "SALES_ORDER_LINE_NOT_FOUND", {"sales_order_item_id": "x"})

  def test_carries_the_raw_db_error(self) -> None:
    error = Exception("boom")
    result = fail_db(error)
    assert (result.ok, result.code, result.db_error) == (False, None, error)


# ── create-invoice-from-order.test.ts: pickLines and deliveryDateFor ────────────────────────────────────────────


ORDER = make_sales_order(
  items=[
    item(id=IDS["item1"], quantity=10, delivered_qty=5, invoiced_qty=2, remaining_qty=8),
    item(id=IDS["item2"], sort_order=1, quantity=4, delivered_qty=0, invoiced_qty=4, remaining_qty=0),
    item(id=IDS["item3"], sort_order=2, line_type="text", quantity=0, delivered_qty=0),
  ]
)


def picks(order: dict[str, object], input_: dict[str, object]) -> list[tuple[object, float]]:
  picked, failure = pick_lines(order, input_)
  assert failure is None and picked is not None
  return [(p.item["id"], p.quantity) for p in picked]


def refusal(order: dict[str, object], input_: dict[str, object]) -> tuple[str | None, dict[str, object] | None]:
  picked, failure = pick_lines(order, input_)
  assert picked is None and failure is not None and not failure.ok
  return failure.code, failure.details


class TestPickLines:
  def test_refuses_an_explicit_pick_above_the_remaining_quantity(self) -> None:
    assert refusal(ORDER, {"lines": [{"sales_order_item_id": IDS["item1"], "quantity": 9}]}) == (
      "SALES_ORDER_OVER_INVOICED",
      {"sales_order_item_id": IDS["item1"], "remaining_qty": 8, "requested_qty": 9},
    )

  def test_accepts_an_explicit_pick_at_exactly_the_remaining_quantity(self) -> None:
    assert picks(ORDER, {"lines": [{"sales_order_item_id": IDS["item1"], "quantity": 8}]}) == [(IDS["item1"], 8)]

  def test_derives_remaining_from_quantity_minus_invoiced_qty_when_remaining_qty_is_absent(self) -> None:
    bare = make_sales_order(items=[item(id=IDS["item1"], quantity=10, invoiced_qty=7)])
    code, details = refusal(bare, {"lines": [{"sales_order_item_id": IDS["item1"], "quantity": 4}]})
    assert code == "SALES_ORDER_OVER_INVOICED"
    assert details is not None and details["remaining_qty"] == 3

  def test_refuses_an_explicit_pick_of_a_text_row_or_an_unknown_line(self) -> None:
    assert refusal(ORDER, {"lines": [{"sales_order_item_id": IDS["item3"], "quantity": 1}]})[0] == "SALES_ORDER_LINE_NOT_FOUND"
    assert refusal(ORDER, {"lines": [{"sales_order_item_id": IDS["unknown_item"], "quantity": 1}]}) == (
      "SALES_ORDER_LINE_NOT_FOUND",
      {"sales_order_item_id": IDS["unknown_item"]},
    )

  def test_mode_remaining_default_picks_everything_not_yet_invoiced(self) -> None:
    # item2 is fully invoiced, the text row never counts.
    assert picks(ORDER, {}) == [(IDS["item1"], 8)]

  def test_mode_delivered_picks_delivered_minus_invoiced_capped_at_remaining(self) -> None:
    # item1: delivered 5 - invoiced 2 = 3
    assert picks(ORDER, {"mode": "delivered"}) == [(IDS["item1"], 3)]

  def test_mode_delivered_never_goes_negative_when_more_is_invoiced_than_delivered(self) -> None:
    advance = make_sales_order(
      items=[
        item(id=IDS["item1"], quantity=10, delivered_qty=1, invoiced_qty=5),
        item(id=IDS["item2"], sort_order=1, quantity=10, delivered_qty=6, invoiced_qty=5),
      ]
    )
    assert picks(advance, {"mode": "delivered"}) == [(IDS["item2"], 1)]

  def test_returns_nothing_to_invoice_when_every_line_is_fully_invoiced(self) -> None:
    done = make_sales_order(items=[item(id=IDS["item1"], quantity=4, invoiced_qty=4, remaining_qty=0)])
    assert refusal(done, {})[0] == "SALES_ORDER_NOTHING_TO_INVOICE"
    assert refusal(done, {"mode": "delivered"})[0] == "SALES_ORDER_NOTHING_TO_INVOICE"

  def test_returns_nothing_to_invoice_in_delivered_mode_when_nothing_was_delivered(self) -> None:
    undelivered = make_sales_order(items=[item(quantity=4, delivered_qty=0)])
    assert refusal(undelivered, {"mode": "delivered"})[0] == "SALES_ORDER_NOTHING_TO_INVOICE"

  def test_treats_an_empty_explicit_lines_array_like_no_picks(self) -> None:
    assert [i for i, _q in picks(ORDER, {"lines": []})] == [IDS["item1"]]

  def test_sums_duplicate_picks_of_the_same_line_into_one_invoice_line(self) -> None:
    lines = [{"sales_order_item_id": IDS["item1"], "quantity": 3}, {"sales_order_item_id": IDS["item1"], "quantity": 5}]
    assert picks(ORDER, {"lines": lines}) == [(IDS["item1"], 8)]

  def test_refuses_duplicate_picks_whose_sum_exceeds_the_remaining_quantity(self) -> None:
    # 5 and 4 each fit within the remaining 8; together they do not.
    lines = [{"sales_order_item_id": IDS["item1"], "quantity": 5}, {"sales_order_item_id": IDS["item1"], "quantity": 4}]
    assert refusal(ORDER, {"lines": lines}) == (
      "SALES_ORDER_OVER_INVOICED",
      {"sales_order_item_id": IDS["item1"], "remaining_qty": 8, "requested_qty": 9},
    )

  def test_accepts_a_pick_equal_to_a_float_remainder(self) -> None:
    # 7.5 - 6.9 is 0.5999999999999996 in doubles; the pick must still fit.
    fractional = make_sales_order(items=[item(id=IDS["item1"], quantity=7.5, invoiced_qty=6.9)])
    assert picks(fractional, {"lines": [{"sales_order_item_id": IDS["item1"], "quantity": 0.6}]}) == [(IDS["item1"], 0.6)]
    assert picks(fractional, {}) == [(IDS["item1"], 0.6)]

  def test_rounds_a_summed_fractional_pick_before_comparing_it_to_the_remainder(self) -> None:
    fractional = make_sales_order(items=[item(id=IDS["item1"], quantity=1, invoiced_qty=0.7)])
    # 0.1 + 0.2 = 0.30000000000000004 in doubles; remaining is exactly 0.3.
    lines = [{"sales_order_item_id": IDS["item1"], "quantity": 0.1}, {"sales_order_item_id": IDS["item1"], "quantity": 0.2}]
    assert picks(fractional, {"lines": lines}) == [(IDS["item1"], 0.3)]


class TestDeliveryDateFor:
  def test_is_the_latest_per_line_last_delivery_date_when_every_pick_is_covered_by_deliveries(self) -> None:
    picked = [
      PickedLine(item(id=IDS["item1"], quantity=10, delivered_qty=5, invoiced_qty=2, last_delivery_date="2026-08-20"), 3),
      PickedLine(item(id=IDS["item2"], quantity=4, delivered_qty=4, invoiced_qty=0, last_delivery_date="2026-08-30"), 4),
    ]
    assert delivery_date_for(picked) == "2026-08-30"

  def test_is_none_when_a_pick_exceeds_what_was_delivered_but_not_yet_invoiced(self) -> None:
    # delivered 5 - invoiced 2 = 3 available; picking 4 reaches undelivered quantity.
    picked = [PickedLine(item(id=IDS["item1"], quantity=10, delivered_qty=5, invoiced_qty=2, last_delivery_date="2026-08-20"), 4)]
    assert delivery_date_for(picked) is None
    assert delivery_date_for([PickedLine(item(quantity=10, delivered_qty=0, last_delivery_date=None), 1)]) is None

  def test_is_none_when_any_covered_line_lacks_a_per_line_delivery_date(self) -> None:
    picked = [
      PickedLine(item(id=IDS["item1"], quantity=10, delivered_qty=5, invoiced_qty=0, last_delivery_date="2026-08-20"), 5),
      # Delivered before per-line dates existed: no date to anchor on.
      PickedLine(item(id=IDS["item2"], quantity=4, delivered_qty=4, invoiced_qty=0, last_delivery_date=None), 4),
    ]
    assert delivery_date_for(picked) is None

  def test_tolerates_float_drift_in_the_covered_check(self) -> None:
    picked = [PickedLine(item(id=IDS["item1"], quantity=7.5, delivered_qty=7.5, invoiced_qty=6.9, last_delivery_date="2026-08-30"), 0.6)]
    assert delivery_date_for(picked) == "2026-08-30"
