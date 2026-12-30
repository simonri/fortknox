"""Ports of src/lib/webshop-orders/__tests__/kustom-settlement.test.ts (26): a Kustom settlement report read into Orders-page rows."""

import re
from collections.abc import Sequence
from typing import Any

import pytest
from api.webshop_orders.booking_lines import build_order_booking
from api.webshop_orders.kustom_settlement import (
  KUSTOM_SETTLEMENT_MAX_ROWS,
  KustomRefused,
  KustomSettlementFile,
  KustomSettlementReport,
  kustom_capture_external_id,
  kustom_import,
  kustom_order_numbers,
  kustom_refund_external_id,
  parse_kustom_settlement_report,
)

SUMMARY_HEADER = ";".join(
  [
    "total_sale_amount;total_fee_amount;total_return_amount;total_reversal_amount;total_commission_amount",
    "total_holdback_amount;total_repay_amount;total_release_amount;total_fee_correction_amount;total_settlement_amount",
    "total_tax_amount;payment_reference;settlement_currency;payout_date;merchant_id;merchant_settlement_type",
  ]
)
TX_HEADER = ";".join(
  [
    "type;capture_date;sale_date;order_id;short_order_id;capture_id;merchant_reference1;merchant_reference2;amount;posting_currency",
    "refund_id;purchase_country;tax_rate_1;tax_amount_1;tax_rate_2;tax_amount_2;shipping_address_country;ipp_device_id",
  ]
)
SUMMARY = "1862.00;18.10;300.00;0.00;0.00;0.00;0.00;0.00;0.00;1539.37;4.53;PAY123;SEK;2026-11-19T00:00:00.000Z;M100;NET"
MORNING = "2026-11-18T09:00:00.000Z"

type Vat = Sequence[tuple[str, str]]


def tx(
  type_: str,
  order: str,
  amount: str,
  *,
  capture: str = MORNING,
  sale: str | None = None,
  capture_id: str = "",
  ref: str = "",
  refund_id: str = "",
  country: str = "SE",
  ship_to: str = "",
  device: str = "",
  vat: Vat = (),
) -> str:
  pairs = [*vat, ("", ""), ("", "")][:2]
  short = f"{order[:4].upper()}-1"
  head = [type_, capture, sale or capture, order, short, capture_id, ref, "", amount, "SEK", refund_id, country]
  return ";".join([*head, *pairs[0], *pairs[1], ship_to, device])


def summary_of(sales: str, returns: str, settlement: str) -> str:
  """The summary of a payout of only `sales` and `returns`, nothing else."""
  return f"{sales};0.00;{returns};0.00;0.00;0.00;0.00;0.00;0.00;{settlement};0.00;PAY9;SEK;2026-11-19T00:00:00.000Z;M100;NET"


def sale(capture_id: str, amount: str, *, ref: str | None = None, **fields: Any) -> str:
  return tx("SALE", f"o-{capture_id}", amount, capture_id=capture_id, ref=ref or f"R-{capture_id}", **fields)


def ret(refund_id: str, amount: str, *, ref: str | None = None, **fields: Any) -> str:
  return tx("RETURN", f"o-{refund_id}", amount, refund_id=refund_id, ref=ref or f"R-{refund_id}", **fields)


# An invented payout: two sales (one 25 %, one 25 % + 12 %), one return, two fees. 1250.00 + 612.00 - 300.00 - 18.10 - 4.53 = 1539.37.
ROWS = [
  tx("SALE", "aaaa1111", "1250.00", sale="2026-11-17T20:00:00.000Z", capture_id="cap-1", ref="REFA", vat=[("2500", "250.00")]),
  tx("FEE", "aaaa1111", "12.50", capture_id="cap-1"),
  tx("SALE", "bbbb2222", "612.00", capture="2026-11-18T23:30:00.000Z", capture_id="cap-2", ref="REFB", vat=[("2500", "100.00"), ("1200", "12.00")]),
  tx("FEE", "bbbb2222", "5.60", capture="2026-11-18T23:30:00.000Z", capture_id="cap-2"),
  tx(
    "RETURN",
    "cccc3333",
    "300.00",
    capture="2026-11-18T07:00:00.000Z",
    sale="2026-10-02T10:00:00.000Z",
    ref="REFC",
    refund_id="ref-1",
    vat=[("2500", "60.00")],
  ),
]


def report(rows: Sequence[str] = ROWS, *, summary: str = SUMMARY, header: str = TX_HEADER) -> str:
  return "\n".join([SUMMARY_HEADER, summary, header, *rows])


def read(content: str) -> KustomSettlementFile:
  outcome = parse_kustom_settlement_report(content)
  assert isinstance(outcome, KustomSettlementFile), outcome
  return outcome


def imported(content: str, known_elsewhere: frozenset[str] = frozenset()) -> KustomSettlementReport:
  return kustom_import(read(content), known_elsewhere)


def refusal(content: str) -> str:
  outcome = parse_kustom_settlement_report(content)
  return outcome.code if isinstance(outcome, KustomRefused) else "ok"


def subset(row: Any, *keys: str) -> dict[str, Any]:
  return {key: row[key] for key in keys}


class TestPayout:
  def test_reads_the_payout_summary_for_booking_the_bank_row(self) -> None:
    payout = read(report()).payout
    assert {k: float(v) if hasattr(v, "is_finite") else v for k, v in payout.items()} == {
      "reference": "PAY123",
      "merchantId": "M100",
      "payoutDate": "2026-11-19",
      "currency": "SEK",
      "sales": 1862,
      "returns": 300,
      "reversals": 0,
      "fees": 18.1,
      "feeVat": 4.53,
      "holdback": 0,
      "release": 0,
      "other": 0,
      "settlement": 1539.37,
    }

  def test_names_reversals_holdbacks_and_releases_and_nets_the_rest_as_other(self) -> None:
    # 1862 - 300 - 50 (reversal) - 18.10 - 4.53 - 100 (holdback) + 40 (release) = 1429.37; a correction of -9.37 makes 1420.00.
    summary = "1862.00;18.10;300.00;50.00;0.00;100.00;0.00;40.00;0.00;1420.00;4.53;PAY123;SEK;2026-11-19T00:00:00.000Z;M100;NET"
    payout = read(report(summary=summary)).payout
    assert [float(payout[k]) for k in ("reversals", "holdback", "release", "other", "settlement")] == [50, 100, 40, -9.37, 1420]


class TestRows:
  def test_every_sale_is_an_order_and_every_return_a_refund_and_fees_stay_off_the_page(self) -> None:
    rows = imported(report()).rows
    assert [(r["row_type"], r["external_id"], r["total"]) for r in rows] == [
      ("order", kustom_capture_external_id("M100", "cap-1"), 1250),
      ("order", kustom_capture_external_id("M100", "cap-2"), 612),
      ("refund", kustom_refund_external_id("M100", "ref-1"), -300),
    ]
    # The stored key's format: another one would import the same file twice.
    assert [rows[0]["external_id"], rows[2]["external_id"]] == ["kustom_M100_capture_cap-1", "kustom_M100_refund_ref-1"]
    assert all((r["platform"], r["store_scope"]) == ("kustom", "M100") for r in rows)
    expected = {
      "order_number": "REFA",
      "payment_method": "kustom",
      "payment_method_title": "Kustom",
      "gateway_reference": "PAY123",
      "customer_country": "SE",
      "currency": "SEK",
      "is_paid": True,
      "status": "paid",
    }
    assert subset(rows[0], *expected) == expected
    assert (rows[2]["status"], rows[2]["is_paid"]) == ("refund", True)

  def test_dates_a_sale_by_the_swedish_day_it_was_captured_not_the_payout_or_the_utc_day(self) -> None:
    # 23:30 UTC on the 18th is 00:30 on the 19th in Stockholm; a return is dated when it was registered, not by the original sale.
    assert [(r["order_date"], r["paid_date"]) for r in imported(report()).rows] == [
      ("2026-11-17", "2026-11-18"),
      ("2026-11-19", "2026-11-19"),
      ("2026-11-18", "2026-11-18"),
    ]

  def test_reads_a_timestamp_without_an_offset_as_utc_as_kustom_writes_it(self) -> None:
    rows = [sale("cap-1", "125.00", capture="2026-12-31T23:30:00", vat=[("2500", "25.00")])]
    # New Year's Eve 23:30 UTC is New Year's Day in Sweden: the next year.
    assert imported(report(rows, summary=summary_of("125.00", "0.00", "125.00"))).rows[0]["paid_date"] == "2027-01-01"

  def test_splits_vat_per_rate_so_net_plus_vat_is_the_amount(self) -> None:
    rows = imported(report()).rows
    assert (rows[0]["vat_breakdown"], rows[0]["total_tax"]) == ([{"rate": 25, "net": 1000, "tax": 250}], 250)
    assert rows[1]["vat_breakdown"] == [{"rate": 25, "net": 400, "tax": 100}, {"rate": 12, "net": 100, "tax": 12}]
    # A refund's total is negative; its buckets are signed against the row.
    assert (rows[2]["vat_breakdown"], rows[2]["total_tax"]) == ([{"rate": 25, "net": 240, "tax": 60}], -60)

  def test_books_every_row_it_imports_balanced_and_with_no_gap(self) -> None:
    booked = []
    for row in imported(report()).rows:
      booking = build_order_booking(order={**row, "total_sek": row["total"], "exchange_rate": 1, "ships_nothing": False}, settings=None)
      booked.append((booking.gap, [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in booking.lines]))
    assert booked == [
      (None, [("1686", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]),
      (None, [("1686", 612, 0), ("3001", 0, 400), ("2611", 0, 100), ("3002", 0, 100), ("2621", 0, 12)]),
      # The return reverses revenue and output VAT against the receivable.
      (None, [("1686", 0, 300), ("3001", 240, 0), ("2611", 60, 0)]),
    ]

  def test_gives_the_rounding_ore_to_the_largest_bucket(self) -> None:
    # 33.37 at 25 %: VAT 6.67, 6.67 / 0.25 = 26.68, so 0.02 is rounding.
    rows = imported(report([sale("cap-4", "33.37", vat=[("2500", "6.67")])], summary=summary_of("33.37", "0.00", "33.37"))).rows
    assert [{k: float(v) for k, v in bucket.items()} for bucket in rows[0]["vat_breakdown"]] == [{"rate": 25, "net": 26.7, "tax": 6.67}]

  def test_takes_two_ore_of_vat_rounding_per_rate_carried_into_the_net_and_no_more(self) -> None:
    rows = [
      # 25.02 on 125.00 is two öre off 25.00: net 100.08 and the sum misses by 0.10 kr, which is still rounding.
      sale("cap-r2", "125.00", vat=[("2500", "25.02")]),
      # Three öre off is not.
      sale("cap-r3", "125.00", vat=[("2500", "25.03")]),
      # Two öre of VAT on nothing is within the tolerance but leaves no revenue under the VAT.
      sale("cap-r0", "0.00", vat=[("2500", "0.02")]),
    ]
    result = imported(report(rows, summary=summary_of("250.00", "0.00", "250.00")))
    assert [(r["is_paid"], [{k: float(v) for k, v in b.items()} for b in r["vat_breakdown"]]) for r in result.rows] == [
      (True, [{"rate": 25, "net": 99.98, "tax": 25.02}]),
      (False, []),
      (False, []),
    ]

  def test_reads_a_comma_delimited_export_with_a_bom_and_crlf_line_ends(self) -> None:
    assert len(imported("\ufeff" + report().replace(";", ",").replace("\n", "\r\n")).rows) == 3

  def test_reads_the_signed_export_the_same_way(self) -> None:
    content = report().replace(";300.00;SEK;ref-1", ";-300.00;SEK;ref-1", 1).replace(";60.00", ";-60.00", 1)
    row = imported(content).rows[2]
    assert (row["total"], row["total_tax"], row["vat_breakdown"]) == (-300, -60, [{"rate": 25, "net": 240, "tax": 60}])


class TestHeld:
  def test_a_sale_whose_vat_does_not_add_up_is_held_and_such_a_return_has_no_split(self) -> None:
    rows = [
      # 25 % VAT of 100.00 would be 20.00: half the amount carries no VAT the report explains, so the split is a guess.
      sale("cap-5", "200.00", vat=[("2500", "20.00")]),
      # 0.40 kr off at 25 % is more than rounding (at most 0.10 kr).
      sale("cap-6", "125.40", vat=[("2500", "25.00")]),
      # No VAT on the row at all.
      sale("cap-7", "50.00"),
      ret("ref-7", "80.00"),
    ]
    result = imported(report(rows, summary=summary_of("375.40", "80.00", "295.40")))
    assert [(r["external_id"], r["is_paid"], r["status"], r["vat_breakdown"]) for r in result.rows] == [
      ("kustom_M100_capture_cap-5", False, "needs_review", []),
      ("kustom_M100_capture_cap-6", False, "needs_review", []),
      ("kustom_M100_capture_cap-7", False, "needs_review", []),
      # A refund row is bookable whatever its status: without a split, bulk and day booking refuse it.
      ("kustom_M100_refund_ref-7", True, "refund", []),
    ]
    assert result.rows[0]["payment_method_title"] == "Kustom: momsen i rapporten går inte ihop med beloppet, bokför manuellt"
    assert (result.sales_held, result.returns_held, result.returns_left_out) == (3, 1, {"count": 0, "total": 0})

  def test_a_sale_shipped_outside_sweden_is_held(self) -> None:
    vat = [("2500", "25.00")]
    rows = [
      sale("cap-dk", "125.00", ship_to="DK", vat=vat),
      # No shipping country: the purchase country decides Sweden-or-not.
      sale("cap-no", "125.00", country="NO", vat=vat),
      ret("ref-dk", "125.00", ship_to="DK", vat=vat),
    ]
    result = imported(report(rows, summary=summary_of("250.00", "125.00", "125.00")))
    assert [(r["customer_country"], r["is_paid"], r["status"], len(r["vat_breakdown"])) for r in result.rows] == [
      ("DK", False, "needs_review", 1),
      ("NO", False, "needs_review", 1),
      ("DK", True, "refund", 0),
    ]
    assert "utanför Sverige" in (result.rows[0]["payment_method_title"] or "")
    assert (result.sales_held, result.returns_held) == (2, 1)

  def test_an_in_store_sale_is_held_and_its_return_left_out_as_the_till_books_those(self) -> None:
    rows = [sale("cap-shop", "125.00", device="T-1", vat=[("2500", "25.00")]), ret("ref-shop", "25.00", device="T-1", vat=[("2500", "5.00")])]
    result = imported(report(rows, summary=summary_of("125.00", "25.00", "100.00")))
    assert [(r["row_type"], r["is_paid"], r["payment_method_title"]) for r in result.rows] == [("order", False, "Kustom: köp i butik, bokför manuellt")]
    assert result.returns_left_out == {"count": 1, "total": 25}
    # The till comes before the shop's feed as the reason.
    known = imported(report(rows, summary=summary_of("125.00", "25.00", "100.00")), frozenset({"R-cap-shop"}))
    assert known.rows[0]["payment_method_title"] == "Kustom: köp i butik, bokför manuellt"

  def test_a_sale_the_shop_feed_already_has_is_held_and_its_return_left_out(self) -> None:
    file = read(report())
    assert kustom_order_numbers(file) == ["REFA", "REFB", "REFC"]
    result = kustom_import(file, {"REFA", "REFC"})
    assert [(r["order_number"], r["is_paid"], r["status"]) for r in result.rows] == [("REFA", False, "needs_review"), ("REFB", True, "paid")]
    assert "bokför inte två gånger" in (result.rows[0]["payment_method_title"] or "")
    assert (result.sales_held, result.returns_left_out) == (1, {"count": 1, "total": 300})

  def test_a_return_the_shop_feed_has_is_left_out_also_when_it_shipped_abroad(self) -> None:
    vat = [("2500", "25.00")]
    rows = [
      sale("cap-dk", "125.00", ship_to="DK", ref="WOO-7", vat=vat),
      ret("ref-dk", "125.00", ship_to="DK", ref="WOO-7", vat=vat),
      ret("ref-dk2", "25.00", ship_to="DK", ref="OWN-8", vat=[("2500", "5.00")]),
    ]
    result = imported(report(rows, summary=summary_of("125.00", "150.00", "-25.00")), frozenset({"WOO-7"}))
    # The shop feed's sale and return are not imported again; the return the feed does not have stays for a person, without a split.
    assert [(r["order_number"], r["row_type"], r["payment_method_title"], len(r["vat_breakdown"])) for r in result.rows] == [
      ("WOO-7", "order", "Kustom: ordern finns redan från butiken, bokför inte två gånger", 1),
      ("OWN-8", "refund", "Kustom: levererad utanför Sverige, bokför manuellt", 0),
    ]
    assert result.returns_left_out == {"count": 1, "total": 125}

  def test_finds_an_in_store_mark_in_a_far_column_of_a_wide_header(self) -> None:
    # The header's width is the file's to choose: thousands of extra and in-store columns over hundreds of rows.
    header = ";".join([TX_HEADER, *(f"x_{i}" for i in range(5000)), *(f"ipp_{i}" for i in range(5000))])
    fees = ["FEE;2026-11-18T09:00:00.000Z;;o;O;c;;;1.00;SEK"] * 500
    vat = [("2500", "25.00")]
    in_store = sale("cap-t", "125.00", vat=vat) + ";" * 10000 + "T-9"
    result = imported(report([sale("cap-w", "125.00", vat=vat), *fees, in_store], header=header, summary=summary_of("250.00", "0.00", "250.00")))
    assert [(r["external_id"], r["is_paid"]) for r in result.rows] == [("kustom_M100_capture_cap-w", True), ("kustom_M100_capture_cap-t", False)]
    assert "i butik" in (result.rows[1]["payment_method_title"] or "")


class TestRefused:
  def test_a_report_without_consumer_vat_also_in_the_default_layout_without_refund_id(self) -> None:
    header = "type;capture_date;sale_date;order_id;short_order_id;capture_id;merchant_reference1;amount;posting_currency;purchase_country"
    rows = [f"SALE;{MORNING};{MORNING};aaaa1111;AAAA-1;cap-1;REFA;1250.00;SEK;SE"]
    assert refusal(report(rows, header=header, summary=summary_of("1250.00", "0.00", "1250.00"))) == "KUSTOM_SETTLEMENT_NO_CONSUMER_VAT"

  def test_a_report_whose_returns_have_no_refund_id_as_they_would_have_no_key(self) -> None:
    header = TX_HEADER.replace(";refund_id", "")
    rows = [ret("x", "25.00", vat=[("2500", "5.00")]).replace(";x;", ";", 1)]
    assert refusal(report(rows, header=header, summary=summary_of("0.00", "25.00", "-25.00"))) == "KUSTOM_SETTLEMENT_ID_COLUMNS_MISSING"

  def test_the_same_capture_twice_in_one_file(self) -> None:
    one = sale("cap-1", "125.00", vat=[("2500", "25.00")])
    assert refusal(report([one, one], summary=summary_of("250.00", "0.00", "250.00"))) == "KUSTOM_SETTLEMENT_DUPLICATE_ROW"

  def test_amounts_in_minor_units_rather_than_reading_ore_as_kronor(self) -> None:
    assert refusal(re.sub(r"(\d+)\.(\d{2})", r"\1\2", report())) == "KUSTOM_SETTLEMENT_AMOUNT_FORMAT"

  def test_a_file_whose_rows_do_not_add_up_to_its_summary(self) -> None:
    assert refusal("\n".join(report().split("\n")[:-1])) == "KUSTOM_SETTLEMENT_TOTALS_MISMATCH"

  def test_a_file_cut_inside_a_quoted_field_or_between_two_fields_even_when_its_totals_add_up(self) -> None:
    row = sale("cap-dk", "125.00", vat=[("2500", "25.00")])
    summary = summary_of("125.00", "0.00", "125.00")
    # Cut right after the opening quote of shipping_address_country: the field reads empty, purchase_country SE stands in, and a sale
    # shipped abroad would read as Swedish.
    assert refusal(report([row.removesuffix(";;") + ';"'], summary=summary)) == "KUSTOM_SETTLEMENT_CUT_SHORT"
    # Cut in the last field: the record is as wide as its header.
    assert refusal(report([row + '"'], summary=summary)) == "KUSTOM_SETTLEMENT_CUT_SHORT"
    # Unquoted, cut after the VAT columns: the last record is narrower than the header and has lost the same column.
    assert refusal(report([row.removesuffix(";;")], summary=summary)) == "KUSTOM_SETTLEMENT_CUT_SHORT"
    # A quoted field that closes is read as usual.
    assert refusal(report([row.removesuffix(";;") + ';"SE";'], summary=summary)) == "ok"

  def test_a_report_above_the_row_cap_counting_sales_and_returns_only(self) -> None:
    cap = KUSTOM_SETTLEMENT_MAX_ROWS
    assert cap == 10_000

    def content(count: int, *extra: str) -> str:
      rows = [sale(f"cap-{i}", "1.00", vat=[("2500", "0.20")]) for i in range(count)]
      return report([*rows, *extra], summary=summary_of(f"{count}.00", "0.00", f"{count}.00"))

    assert len(read(content(cap, tx("FEE", "o-cap-0", "0.10"))).entries) == cap
    assert refusal(content(cap + 1)) == "KUSTOM_SETTLEMENT_TOO_MANY_ROWS"

  def test_a_file_that_is_not_a_kustom_settlement_report(self) -> None:
    assert refusal("Datum;Text;Belopp\n2026-11-18;Insättning;100,00") == "KUSTOM_SETTLEMENT_NOT_RECOGNIZED"

  @pytest.mark.parametrize("dates", ["2026-11-18;2026-11-17", "18/11/2026;17/11/2026"])
  def test_a_capture_date_without_its_time_as_the_utc_day_is_not_the_swedish_one(self, dates: str) -> None:
    assert refusal(report().replace(f"{MORNING};2026-11-17T20:00:00.000Z", dates, 1)) == "KUSTOM_SETTLEMENT_DATE_FORMAT"
