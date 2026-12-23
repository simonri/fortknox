"""Port of src/lib/bookkeeping/__tests__/supplier-invoice-line-totals.test.ts.

Feedback seq 983757: a bill that printed its line amounts incl. VAT was staged as if they were net, and 25 % was added on
top again. Synthetic figures: a 1 412.62 line incl. 25 % VAT and a 75.00 fee at 0 %, billed 1 488.00 after
öresavrundning.
"""

from decimal import Decimal as D
from typing import Any

from api.bookkeeping.supplier_invoice_line_totals import (
  SUPPLIER_INVOICE_TOTALS_TOLERANCE,
  LinesReadAsGross,
  PrintedLineAmount,
  exceeds_supplier_invoice_totals_tolerance,
  read_supplier_invoice_lines_as_gross,
  supplier_invoice_lines_incl_vat,
  supplier_invoice_totals_gap,
  supplier_invoice_totals_tolerance,
)
from api.money import Number


def line(total: str, rate: str, vat: str, unit_price: str | None = None) -> dict[str, Any]:
  return {"line_total": D(total), "unit_price": D(unit_price or total), "vat_rate": D(rate), "vat_amount": D(vat)}


def printed(amount: str, rate: str, *, deductible: bool = True) -> PrintedLineAmount:
  return {"amount": D(amount), "rate": D(rate), "deductible": deductible}


GROSS_LINE = line("1412.62", "0.25", "353.16")
FEE_LINE = line("75", "0", "0")
PRINTED = [printed("1412.62", "0.25"), printed("75", "0", deductible=False)]


def read(lines: list[dict[str, Any]], as_printed: list[PrintedLineAmount], total: Number, document_vat: Number) -> LinesReadAsGross:
  answer = read_supplier_invoice_lines_as_gross(lines, as_printed, total, document_vat)
  assert answer is not None
  return answer


class TestSupplierInvoiceTotalsGap:
  def test_is_the_document_total_minus_the_lines_incl_vat_to_the_ore(self) -> None:
    assert supplier_invoice_lines_incl_vat([GROSS_LINE, FEE_LINE]) == D("1840.78")
    assert supplier_invoice_totals_gap(1488, [GROSS_LINE, FEE_LINE]) == D("-352.78")
    assert supplier_invoice_totals_gap(1250, [{"line_total": 1000, "vat_amount": 250}]) == 0


class TestSupplierInvoiceTotalsTolerance:
  def test_is_half_a_krona_plus_half_an_ore_per_line_capped_at_2_00(self) -> None:
    assert SUPPLIER_INVOICE_TOTALS_TOLERANCE == 0.5
    assert [supplier_invoice_totals_tolerance(count) for count in (0, 2, 120, 1000)] == [0.5, 0.51, 1.1, 2]

  def test_refuses_only_past_the_tolerance_on_either_side(self) -> None:
    exceeds = exceeds_supplier_invoice_totals_tolerance
    assert [exceeds(D(gap), 0) for gap in ("0.5", "-0.5", "0.51", "-0.51")] == [False, False, True, True]
    assert [exceeds(D(gap), 2) for gap in ("0.51", "0.52")] == [False, True]

  def test_absorbs_the_per_line_vat_rounding_of_a_long_invoice_120_lines_of_9_98_at_25_percent(self) -> None:
    """Line by line 120 x 2.50 = 300.00; the document's VAT on the sum is 299.40."""
    lines = [{"line_total": D("9.98"), "vat_amount": D("2.5")}] * 120
    gap = supplier_invoice_totals_gap(1497, lines)
    assert gap == D("-0.6")
    assert exceeds_supplier_invoice_totals_tolerance(gap, len(lines)) is False
    assert exceeds_supplier_invoice_totals_tolerance(gap - 1, len(lines)) is True


class TestReadSupplierInvoiceLinesAsGross:
  def test_splits_the_vat_out_of_each_line_when_the_amounts_sum_to_the_total_and_their_vat_to_the_document_vat(self) -> None:
    answer = read([GROSS_LINE, FEE_LINE], PRINTED, 1488, D("282.52"))
    assert (answer["gross_sum"], answer["vat_sum"]) == (D("1487.62"), D("282.52"))
    assert answer["lines"] == [line("1130.1", "0.25", "282.52"), FEE_LINE]
    # net + VAT is the printed amount exactly; what is left is öresavrundning.
    assert supplier_invoice_totals_gap(1488, answer["lines"]) == D("0.38")

  def test_scales_the_unit_price_with_the_line(self) -> None:
    answer = read([line("250", "0.25", "62.5", unit_price="125")], [printed("250", "0.25")], 250, 50)
    assert answer["lines"] == [line("200", "0.25", "50", unit_price="100")]

  def test_handles_the_reduced_rates_line_by_line(self) -> None:
    answer = read([line("112", "0.12", "13.44"), line("106", "0.06", "6.36")], [printed("112", "0.12"), printed("106", "0.06")], 218, 18)
    assert [(row["line_total"], row["vat_amount"]) for row in answer["lines"]] == [(100, 12), (100, 6)]

  def test_keeps_a_foreign_rate_line_whole_as_cost_its_vat_is_not_deductible_here(self) -> None:
    """119.00 printed incl. 19 % foreign VAT, priced net as 119 + 22.61 = 141.61."""
    answer = read([line("141.61", "0", "0")], [printed("119", "0.19", deductible=False)], 119, 19)
    assert answer["lines"] == [line("119", "0", "0")]
    assert answer["vat_sum"] == 19

  def test_refuses_when_the_line_amounts_do_not_reach_the_total(self) -> None:
    assert read_supplier_invoice_lines_as_gross([GROSS_LINE, FEE_LINE], PRINTED, 1600, D("282.52")) is None

  def test_refuses_when_the_vat_inside_the_lines_does_not_match_the_document_vat(self) -> None:
    assert read_supplier_invoice_lines_as_gross([GROSS_LINE, FEE_LINE], PRINTED, 1488, 0) is None
    assert read_supplier_invoice_lines_as_gross([GROSS_LINE, FEE_LINE], PRINTED, 1488, D("353.16")) is None

  def test_refuses_when_there_is_no_vat_to_split_out(self) -> None:
    assert read_supplier_invoice_lines_as_gross([FEE_LINE], [PRINTED[1]], 75, 0) is None
