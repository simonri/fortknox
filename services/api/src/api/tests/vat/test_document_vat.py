"""Port of src/lib/vat/__tests__/document-vat.test.ts."""

from decimal import Decimal
from typing import Any

from api.money import multiply_ore, round_ore, round_ore_double
from api.vat.document_vat import DocumentVatResult, allocate_document_vat, stated_vat_from_extraction, stated_vat_tolerance


def D(value: float | str) -> Decimal:
  return Decimal(str(value))


def line(total: float, rate: float, override: float | None = None) -> dict[str, Any]:
  return {"lineTotal": D(total), "rate": D(rate), **({} if override is None else {"overrideVat": D(override)})}


def stated(rate: float, vat: float) -> dict[str, Any]:
  return {"rate": D(rate), "vatAmount": D(vat)}


def ok(result: DocumentVatResult) -> DocumentVatResult:
  assert result.ok, result
  return result


def vats(result: DocumentVatResult) -> list[Decimal]:
  return [round_ore(D(vat)) for vat in result.line_vat]


def total(values: list[Decimal]) -> Decimal:
  return round_ore(sum(values, Decimal(0)))


def by_rate(result: DocumentVatResult) -> list[tuple[Any, ...]]:
  return [(D(r["rate"]), round_ore(D(r["base"])), round_ore(D(r["vat"])), r["source"]) for r in result.by_rate]


class TestAllocateDocumentVatOnTheSummedBase:
  def test_two_lines_carry_the_vat_of_their_sum(self) -> None:
    # SF-CE-202608: 3 864,11, not 3 864,12 (crm#1367).
    result = ok(allocate_document_vat([line(17564.15, 0.25), line(-2107.7, 0.25)]))
    assert total(vats(result)) == D("3864.11")
    assert by_rate(result) == [(D("0.25"), D("15456.45"), D("3864.11"), "computed")]
    # Each line moves at most one öre from its own rounding.
    for vat, own in zip(vats(result), (17564.15, -2107.7), strict=True):
      assert abs(vat - multiply_ore(D(own), D("0.25"))) <= D("0.01")

  def test_120_lines_carry_the_vat_of_the_sum(self) -> None:
    result = ok(allocate_document_vat([line(9.98, 0.25)] * 120))
    assert total(vats(result)) == D("299.4")
    assert set(vats(result)) <= {D("2.49"), D("2.5")}

  def test_one_line_is_exactly_the_rounded_product(self) -> None:
    for amount, rate in ((100.02, 0.25), (9.99, 0.12), (10.25, 0.06), (-41.3, 0.25)):
      assert vats(ok(allocate_document_vat([line(amount, rate)]))) == [D(round_ore_double(amount * rate))]

  def test_rounds_exact_halves_without_float_drift(self) -> None:
    # 0,25 x 6 % = 0,015 exactly: half up to 0,02.
    assert vats(ok(allocate_document_vat([line(0.25, 0.06)]))) == [D("0.02")]
    # 12,50 x 12 % = 1,50; 0,645 -> 0,65 twice, on the sum 21,50 x 6 % = 1,29.
    halves = ok(allocate_document_vat([line(12.5, 0.12), line(10.75, 0.06), line(10.75, 0.06)]))
    assert by_rate(halves) == [(D("0.12"), D("12.5"), D("1.5"), "computed"), (D("0.06"), D("21.5"), D("1.29"), "computed")]
    assert total(vats(halves)[1:]) == D("1.29")

  def test_keeps_the_rates_apart_highest_first(self) -> None:
    result = ok(allocate_document_vat([line(100, 0.06), line(200, 0.25), line(50, 0)]))
    assert [(rate, vat) for rate, _, vat, _ in by_rate(result)] == [(D("0.25"), 50), (D("0.06"), 6), (0, 0)]
    assert vats(result) == [6, 50, 0]

  def test_a_rate_with_only_negative_lines_carries_negative_vat_on_every_line(self) -> None:
    result = ok(allocate_document_vat([line(-4.4, 0.25), line(-440.93, 0.25), line(-1046.95, 0.25)]))
    assert total(vats(result)) == multiply_ore(D("-1492.28"), D("0.25"))
    assert all(vat < 0 for vat in vats(result))

  def test_never_moves_a_line_to_zero_or_across_its_sign(self) -> None:
    # 0,02 x 25 % = 0,005 each: per line 0,01 + 0,01, on the sum 0,01. Moving either would leave it at 0, which reads as "no
    # VAT stored", so nothing moves.
    assert vats(ok(allocate_document_vat([line(0.02, 0.25), line(0.02, 0.25)]))) == [D("0.01"), D("0.01")]

  def test_breaks_ties_deterministically_larger_line_first_then_the_earlier(self) -> None:
    # On the sum 0,50 x 25 % = 0,13, per line 0,14: the larger line gives back the öre.
    assert vats(ok(allocate_document_vat([line(0.1, 0.25), line(0.3, 0.25), line(0.1, 0.25)]))) == [D("0.03"), D("0.07"), D("0.03")]
    # 0,20 x 25 % = 0,05, per line 0,06: the earlier line gives it back.
    assert vats(ok(allocate_document_vat([line(0.1, 0.25), line(0.1, 0.25)]))) == [D("0.02"), D("0.03")]


class TestAllocateDocumentVatPerLineOverrides:
  def test_keeps_an_override_and_computes_the_others_on_their_own_base(self) -> None:
    result = ok(allocate_document_vat([line(1000, 0.25, 120), line(9.98, 0.25), line(9.98, 0.25)]))
    assert vats(result)[0] == 120
    assert total(vats(result)[1:]) == multiply_ore(D("19.96"), D("0.25"))
    rate, _, vat, source = by_rate(result)[0]
    assert (rate, vat, source) == (D("0.25"), D("124.99"), "computed")

  def test_reports_a_rate_whose_every_line_carries_an_override(self) -> None:
    assert by_rate(ok(allocate_document_vat([line(100, 0.25, 24.99)]))) == [(D("0.25"), 100, D("24.99"), "overrides")]


class TestAllocateDocumentVatStatedByTheDocument:
  def test_books_the_stated_figure_within_the_per_line_rounding(self) -> None:
    result = ok(allocate_document_vat([line(17564.15, 0.25), line(-2107.7, 0.25)], [stated(0.25, 3864.12)]))
    assert total(vats(result)) == D("3864.12")
    assert by_rate(result)[0][2:] == (D("3864.12"), "stated")

  def test_refuses_a_stated_figure_outside_the_tolerance(self) -> None:
    result = allocate_document_vat([line(17564.15, 0.25), line(-2107.7, 0.25)], [stated(0.25, 3864.2)])
    assert (result.ok, result.code) == (False, "VAT_BREAKDOWN_MISMATCH")
    assert result.details is not None
    assert result.details.pop("reason") == "outside_tolerance"
    figures = {"rate": "0.25", "stated": "3864.2", "computed": "3864.11", "tolerance": "0.01"}
    assert {key: D(value) for key, value in result.details.items()} == {key: D(value) for key, value in figures.items()}

  def test_accepts_the_deriving_sellers_per_line_total_across_120_lines(self) -> None:
    result = ok(allocate_document_vat([line(9.98, 0.25)] * 120, [stated(0.25, 300)]))
    assert total(vats(result)) == 300
    assert stated_vat_tolerance(120) == 0.6

  def test_refuses_a_foreign_missing_overridden_or_repeated_rate(self) -> None:
    def refusal(lines: list[dict[str, Any]], *rates: dict[str, Any]) -> tuple[Any, Any]:
      result = allocate_document_vat(lines, rates)
      assert not result.ok
      assert result.details is not None
      return result.details["reason"], D(result.details["rate"])

    lines = [line(100, 0.25), line(100, 0.12)]
    assert refusal(lines, stated(0.06, 6), stated(0.25, 25), stated(0.12, 12)) == ("rate_not_on_lines", D("0.06"))
    assert refusal(lines, stated(0.25, 25)) == ("rate_missing", D("0.12"))
    assert refusal([line(100, 0.25, 20), line(1, 0.25)], stated(0.25, 20.25))[0] == "rate_has_overrides"
    assert refusal(lines, stated(0.25, 25), stated(0.25, 25), stated(0.12, 12))[0] == "duplicate_rate"

  def test_accepts_a_stated_zero_rate_only_with_zero_vat(self) -> None:
    assert vats(ok(allocate_document_vat([line(100, 0)], [stated(0, 0)]))) == [0]
    refused = allocate_document_vat([line(100, 0)], [stated(0, 1)])
    assert refused.details is not None
    assert refused.details["reason"] == "outside_tolerance"


def test_the_tolerance_is_half_an_ore_per_line_at_least_an_ore_and_at_most_2_kr() -> None:
  assert [stated_vat_tolerance(lines) for lines in (1, 3, 4, 10_000)] == [0.01, 0.01, 0.02, 2]


class TestStatedVatFromExtraction:
  def test_reads_the_breakdown_for_the_rates_the_lines_carry(self) -> None:
    extracted = {"vatBreakdown": [{"rate": 25, "amount": 250}, {"rate": 12, "amount": 12}]}
    assert stated_vat_from_extraction(extracted, [0.25, 0.12, 0]) == [{"rate": 0.25, "vatAmount": 250}, {"rate": 0.12, "vatAmount": 12}]

  def test_answers_none_when_the_breakdown_misses_a_rate(self) -> None:
    assert stated_vat_from_extraction({"vatBreakdown": [{"rate": 25, "amount": 250}]}, [0.25, 0.12]) is None

  def test_falls_back_to_the_vat_total_when_every_charged_line_carries_one_rate(self) -> None:
    assert stated_vat_from_extraction({"totals": {"vatAmount": 3864.11}}, [0.25, 0.25, 0]) == [{"rate": 0.25, "vatAmount": 3864.11}]
    assert stated_vat_from_extraction({"totals": {"vatAmount": 100}}, [0.25, 0.12]) is None
    assert stated_vat_from_extraction({"totals": {"vatAmount": None}}, [0.25]) is None
    assert stated_vat_from_extraction(None, [0.25]) is None
