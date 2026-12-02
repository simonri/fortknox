"""Accounted's src/lib/__tests__/money.test.ts against api.money (same scenarios, same expected values).

The TS helpers return doubles; the port returns the Decimal of that double (`from_double`), and `round_ore_double`
is the double-returning form, used here wherever the TS asserted with Object.is (the sign of zero, NaN).
"""

import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.money import ORE_ROUNDING_ACCOUNT, ORE_TOLERANCE, equal_ore, is_zero_ore, round_ore, round_ore_double, sum_ore, truncate_to_whole_kronor
from api.tests.port_manifest import behind_pin


def is_negative_zero(value: Decimal) -> bool:
  return value == 0 and value.is_signed()


class TestRoundOre:
  def test_rounds_exact_half_ore_values_up_where_naive_math_round_fails(self) -> None:
    assert round_ore(1.005) == Decimal("1.01")
    assert round_ore(2.675) == Decimal("2.68")
    assert round_ore(0.615) == Decimal("0.62")

  def test_rounds_exact_halves_up_at_every_magnitude_not_only_near_1(self) -> None:
    assert round_ore(2.135) == Decimal("2.14")
    assert round_ore(8.575) == Decimal("8.58")
    assert round_ore(10.075) == Decimal("10.08")
    assert round_ore(1005.005) == Decimal("1005.01")
    assert round_ore(12345.675) == Decimal("12345.68")

  def test_leaves_well_formed_decimals_untouched(self) -> None:
    assert round_ore(1.234) == Decimal("1.23")
    assert round_ore(1.235) == Decimal("1.24")
    assert round_ore(100) == Decimal("100")
    assert round_ore(1234.56) == Decimal("1234.56")

  def test_leaves_well_formed_decimals_untouched_at_large_magnitude_too(self) -> None:
    assert round_ore(98765.43) == Decimal("98765.43")
    assert round_ore(1234567.89) == Decimal("1234567.89")
    assert round_ore(99999999.99) == Decimal("99999999.99")
    assert round_ore(12345.671) == Decimal("12345.67")
    assert round_ore(12345.679) == Decimal("12345.68")

  def test_collapses_accumulated_float_drift(self) -> None:
    assert round_ore(0.1 + 0.2) == Decimal("0.3")
    assert round_ore(16073.999999999998) == Decimal("16074")

  def test_preserves_the_sign_of_negative_zero(self) -> None:
    assert math.copysign(1, round_ore_double(-0.0)) == -1
    assert is_negative_zero(round_ore(-0.0))
    assert round_ore(0) == 0

  def test_collapses_a_sub_ore_negative_to_a_plain_zero_never_negative_zero(self) -> None:
    assert math.copysign(1, round_ore_double(-0.001)) == 1
    assert not is_negative_zero(round_ore(-0.001))
    assert round_ore(-0.001) == 0
    assert round_ore(-0.004) == 0
    assert round_ore(-0.006) == Decimal("-0.01")

  def test_passes_non_finite_values_through_untouched(self) -> None:
    assert math.isnan(round_ore_double(math.nan))
    assert round_ore(math.nan).is_nan()
    assert round_ore_double(math.inf) == math.inf
    assert round_ore_double(-math.inf) == -math.inf
    assert round_ore(math.inf) == Decimal("Infinity")
    assert round_ore(-math.inf) == Decimal("-Infinity")

  def test_handles_negative_amounts(self) -> None:
    assert round_ore(-1.234) == Decimal("-1.23")
    assert round_ore(-99.999) == Decimal("-100")
    # Negative exact halves round toward +Infinity (Math.round's asymmetry, a founder decision).
    assert round_ore(-1.005) == Decimal("-1")
    assert round_ore(-10.075) == Decimal("-10.07")
    assert round_ore(-12345.675) == Decimal("-12345.67")

  def test_rounds_every_positive_exact_half_up_across_a_full_sweep_of_magnitudes(self) -> None:
    failures: list[str] = []
    for thousandths in range(5, 200_000, 10):
      literal = f"{thousandths // 1000}.{thousandths % 1000:03d}"
      expected = float(f"{(thousandths + 5) // 10}e-2")
      actual = round_ore_double(float(literal))
      if actual != expected or math.copysign(1, actual) != math.copysign(1, expected):
        failures.append(f"{literal} -> {actual}, expected {expected}")
    assert failures == []


class TestTruncateToWholeKronor:
  def test_drops_the_ore_entirely_truncation_never_rounding(self) -> None:
    assert truncate_to_whole_kronor(16073.84) == Decimal("16073")
    assert truncate_to_whole_kronor(16073.99) == Decimal("16073")
    assert truncate_to_whole_kronor(16073.5) == Decimal("16073")
    assert truncate_to_whole_kronor(0.84) == 0

  def test_leaves_whole_krona_amounts_untouched(self) -> None:
    assert truncate_to_whole_kronor(16073) == Decimal("16073")
    assert truncate_to_whole_kronor(0) == 0

  def test_does_not_lose_a_krona_to_ieee_drift_just_below_an_integer(self) -> None:
    assert truncate_to_whole_kronor(16073.999999999998) == Decimal("16074")
    assert truncate_to_whole_kronor(6.999999999999999) == Decimal("7")

  def test_truncates_negative_amounts_toward_zero_and_normalizes_negative_zero(self) -> None:
    assert truncate_to_whole_kronor(-5.99) == Decimal("-5")
    assert truncate_to_whole_kronor(-0.84) == 0
    assert not is_negative_zero(truncate_to_whole_kronor(-0.84))


class TestOreTolerance:
  def test_is_half_an_ore(self) -> None:
    assert ORE_TOLERANCE == Decimal("0.005")

  def test_treats_sub_ore_float_drift_as_equal(self) -> None:
    assert equal_ore(0.1 + 0.2, 0.3) is True
    assert equal_ore(100.001, 100.0) is True

  def test_flags_a_real_one_ore_discrepancy_as_not_equal(self) -> None:
    assert equal_ore(100.01, 100.0) is False

  def test_is_zero_ore_absorbs_drift_around_zero(self) -> None:
    assert is_zero_ore(0.1 + 0.2 - 0.3) is True
    assert is_zero_ore(0.01) is False


class TestSumOre:
  def test_sums_then_rounds_once(self) -> None:
    assert sum_ore([0.1, 0.2]) == Decimal("0.3")
    assert sum_ore([1.005, 1.005]) == Decimal("2.01")
    assert sum_ore([]) == 0

  def test_rounds_a_large_total_half_up_like_round_ore_does(self) -> None:
    assert sum_ore([10000, 0.075]) == Decimal("10000.08")
    assert sum_ore([8.575]) == Decimal("8.58")


class TestLegacyBokslutRounding:
  @pytest.mark.needs_stub("api.closing.service.round_ore")
  def test_exposes_the_same_round_ore_and_ore_tolerance_from_the_legacy_path(self) -> None:
    from api.closing import service as legacy

    assert legacy.round_ore(1.005) == Decimal("1.01")
    assert legacy.round_ore(10.075) == Decimal("10.08")
    assert legacy.ORE_TOLERANCE == ORE_TOLERANCE  # type: ignore[attr-defined]


class TestOreRoundingAccount:
  def test_is_a_real_bas_2026_account_named_ores_och_kronutjamning(self) -> None:
    from api.accounts.service import get_bas_reference

    reference = get_bas_reference(ORE_ROUNDING_ACCOUNT)
    assert ORE_ROUNDING_ACCOUNT == "3740"
    assert reference is not None
    assert reference["account_name"] == "Öres- och kronutjämning"
    assert reference["account_class"] == 3

  def test_is_the_ts_constant(self) -> None:
    # The half of the case that needs no BAS catalogue.
    assert ORE_ROUNDING_ACCOUNT == "3740"


# ── At the pin: the input parsers and multiplyOre/roundToWholeKronor of lib/money.ts ───────────────────────────
#
# They arrive with src/lib/money.ts at f55bc8614 (platform.delta.07): each case is behind_pin until then, so its
# executor brings api.money (and these names, if it spells them otherwise) to the pin. The TS returns doubles; `num`
# reads whatever numeric type the port returns as one, and `is_plus_zero` is Object.is(x, 0).

MONEY_AT_PIN = behind_pin("files", "src/lib/money.ts", "the amount parsers, multiplyOre and roundToWholeKronor")


def money(name: str) -> Any:
  import api.money as module

  return getattr(module, name)


def num(value: Any) -> float | None:
  return None if value is None else float(value)


def is_plus_zero(value: Any) -> bool:
  return float(value) == 0 and math.copysign(1.0, float(value)) == 1.0


@MONEY_AT_PIN
class TestMultiplyOre:
  def test_rounds_the_decimal_product_not_the_float_one_half_away_from_zero(self) -> None:
    multiply_ore = money("multiply_ore")
    # 33.33 * 11.5 is 383.29499999999996 as a double and 383.295 in decimals: what round(a * b, 2) answers in SQL.
    assert round_ore(33.33 * 11.5) == Decimal("383.29")
    assert num(multiply_ore(33.33, 11.5)) == 383.3
    assert num(multiply_ore(79999.99, 11.5)) == 919999.89
    assert num(multiply_ore(80000.01, 10.25)) == 820000.1
    assert num(multiply_ore(1.005, 10.25)) == 10.3
    assert num(multiply_ore(1.005, 1)) == 1.01
    assert num(multiply_ore(100, 11.4532871)) == 1145.33

  def test_keeps_exact_products_signs_zero_and_large_or_exponent_written_numbers(self) -> None:
    multiply_ore = money("multiply_ore")
    assert num(multiply_ore(500, 11.5)) == 5750
    assert num(multiply_ore(-33.33, 11.5)) == -383.3
    assert num(multiply_ore(33.33, -11.5)) == -383.3
    assert num(multiply_ore(0, 11.5)) == 0
    assert num(multiply_ore(1e21, 2)) == 2e21
    assert num(multiply_ore(1e-7, 1)) == 0
    assert num(multiply_ore(123456789.12, 9.87654321)) == 1219326312.31
    assert math.isnan(float(multiply_ore(float("nan"), 1)))


@MONEY_AT_PIN
class TestRoundToWholeKronor:
  def test_rounds_to_the_nearest_krona_50_ore_up(self) -> None:
    round_to_whole_kronor = money("round_to_whole_kronor")
    assert num(round_to_whole_kronor(31249.5)) == 31250
    assert num(round_to_whole_kronor(31249.49)) == 31249
    assert num(round_to_whole_kronor(31250)) == 31250

  def test_does_not_flip_a_krona_on_ieee_drift_around_the_half(self) -> None:
    assert num(money("round_to_whole_kronor")(31249.499999999996)) == 31250

  def test_rounds_a_negative_half_toward_zero_and_normalizes_negative_zero(self) -> None:
    round_to_whole_kronor = money("round_to_whole_kronor")
    assert num(round_to_whole_kronor(-0.5)) == 0
    assert is_plus_zero(round_to_whole_kronor(-0.4))
    assert num(round_to_whole_kronor(-1200.5)) == -1200


@MONEY_AT_PIN
class TestParseAmountInput:
  def test_reads_the_swedish_form_a_person_types_or_pastes(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("12 345,67")) == 12345.67
    assert num(parse("1 234 567,89")) == 1234567.89
    assert num(parse("12345,67")) == 12345.67

  def test_accepts_non_breaking_and_narrow_no_break_spaces_as_group_separators(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("12 345,67")) == 12345.67
    assert num(parse("12 345,67")) == 12345.67
    assert num(parse("1 000")) == 1000

  def test_accepts_a_dot_as_decimal_separator(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("12345.67")) == 12345.67
    assert num(parse("12 345.67")) == 12345.67

  def test_reads_dot_or_comma_thousands_when_the_other_mark_is_the_decimal(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("1.234,56")) == 1234.56
    assert num(parse("1,234.56")) == 1234.56
    assert num(parse("1.234.567,89")) == 1234567.89
    assert num(parse("1,234,567.89")) == 1234567.89

  def test_accepts_an_ascii_hyphen_or_a_unicode_minus_sign(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("-500")) == -500
    assert num(parse("−500")) == -500
    assert num(parse("−12 345,67")) == -12345.67

  def test_trims_surrounding_whitespace_and_tolerates_a_half_typed_decimal(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("  100  ")) == 100
    assert num(parse("12,")) == 12
    assert num(parse(",5")) == 0.5

  def test_rounds_to_the_ore_with_round_ore(self) -> None:
    parse = money("parse_amount_input")
    assert num(parse("1,005")) == float(round_ore(1.005))
    assert num(parse("10,075")) == 10.08
    assert num(parse("0,001")) == 0

  def test_never_returns_negative_zero(self) -> None:
    parse = money("parse_amount_input")
    assert is_plus_zero(parse("-0"))
    assert is_plus_zero(parse("-0,001"))

  def test_returns_null_for_empty_or_non_amount_input_instead_of_guessing(self) -> None:
    parse = money("parse_amount_input")
    for value in ["", "   ", "-", ",", "abc", "12 kr", "1e5", "Infinity", "0x10", "12,3,4", "1.234.567", "1,23.45", "12-3", "--5", None]:
      assert parse(value) is None, value


@pytest.mark.xfail(strict=False, reason="the web ports reach these call sites in their own modules' delta chunks; wave 7 makes it strict")
class TestParseAmountInputCallSites:
  """Source checks over the web app, as the TS read its own components. The files are other modules' web ports
  (purchasing's SupplierPaymentDialog, bookkeeping's payment-preview-lines), so these pass only once those land at the
  pin; until wave 7 they are reported, not enforced."""

  WEB = Path(__file__).resolve().parents[6] / "apps/web/src"
  # Each entry names who removes it.
  COMMA_PARSE_ALLOWED = frozenset(
    {
      # Bank-file preview: reads the file's own decimal mark, like the bank parsers it previews.
      "components/import/BankFileColumnMappingStep.tsx",
      # Deleted by the one register review step.
      "components/import/ArticlesEditStep.tsx",
    }
  )

  def read(self, rel: str) -> str:
    return (self.WEB / rel).read_text()

  def ui_files(self) -> list[Path]:
    out: list[Path] = []
    for root in ("components", "routes", "extensions"):
      base = self.WEB / root
      if not base.exists():
        continue
      out += [f for f in base.rglob("*") if f.suffix in (".ts", ".tsx") and "__tests__" not in f.parts and not f.name.endswith(".test.ts")]
    return out

  def test_betalt_i_sek_on_a_supplier_invoice_reads_12_345_67_into_the_preview(self) -> None:
    src = self.read("components/supplier-invoices/SupplierPaymentDialog.tsx")
    assert "from '@/lib/money'" in src or 'from "@/lib/money"' in src
    assert re.search(r"paySekNum = isForeignInvoice \? parseAmountInput\(paySek\)", src)
    assert ".replace(',', '.')" not in src
    assert num(money("parse_amount_input")("12 345,67")) == 12345.67

  def test_belopp_att_betala_opens_at_174_50_and_reads_a_comma_or_a_dot(self) -> None:
    src = self.read("components/supplier-invoices/SupplierPaymentDialog.tsx")
    assert "String(invoice.remaining_amount)" not in src
    assert "useState(() => formatAmountInput(invoice.remaining_amount))" in src
    assert "setPayAmount(formatAmountInput(invoice.remaining_amount))" in src
    assert not re.search(r"(Number|parseFloat)\(payAmount\)", src)
    assert re.search(r"payAmountNum = parseAmountInput\(payAmount\)", src)
    at = src.index('id="payment-amount"')
    field = src[at : src.index("/>", at)]
    assert 'inputMode="decimal"' in field
    assert 'type="number"' not in field
    assert money("format_amount_input")(174.5) == "174,50"

  def test_the_payment_bokforing_rows_read_edited_line_amounts_with_parse_amount_input(self) -> None:
    src = self.read("components/bookkeeping/payment-preview-lines.ts")
    assert re.search(r"function amountOf\(line: EditablePaymentLine\): number \{\s*return parseAmountInput\(line\.amount\) \?\? 0", src)

  def test_no_ui_field_parses_a_typed_number_with_replace_comma_dot(self) -> None:
    pattern = re.compile(r"""replace\(\s*['"],['"]\s*,\s*['"]\.['"]\s*\)""")
    offenders = [str(f.relative_to(self.WEB)) for f in self.ui_files() if pattern.search(f.read_text())]
    assert [f for f in offenders if f not in self.COMMA_PARSE_ALLOWED] == []

  def test_no_ui_module_keeps_a_local_round2_helper(self) -> None:
    pattern = re.compile(r"\b(function round2|const round2 =)")
    assert [str(f.relative_to(self.WEB)) for f in self.ui_files() if pattern.search(f.read_text())] == []


@MONEY_AT_PIN
class TestParseDecimalInput:
  def test_reads_the_same_swedish_forms_as_parse_amount_input_without_rounding(self) -> None:
    parse = money("parse_decimal_input")
    assert num(parse("12 345,6789")) == 12345.6789
    assert num(parse("0,125")) == 0.125
    assert num(parse("10,8642")) == 10.8642
    assert num(parse("−1,5")) == -1.5

  def test_refuses_the_same_ambiguous_or_non_numeric_input(self) -> None:
    parse = money("parse_decimal_input")
    for value in ["", "-", ",", "abc", "1e5", "12,3,4", "1.234.567", None]:
      assert parse(value) is None, value

  def test_never_returns_negative_zero(self) -> None:
    assert is_plus_zero(money("parse_decimal_input")("-0"))


@MONEY_AT_PIN
class TestParseAmountTerm:
  def test_parses_plain_spaced_and_decimal_amounts(self) -> None:
    parse = money("parse_amount_term")
    assert num(parse("14000")) == 14000
    assert num(parse("14 000")) == 14000
    assert num(parse("17 500")) == 17500  # NBSP thousand separator
    assert num(parse("17 500,50")) == 17500.5
    assert num(parse("17500.50")) == 17500.5

  def test_reads_an_amount_with_a_trailing_kr_as_a_list_or_a_total_writes_it(self) -> None:
    parse = money("parse_amount_term")
    assert num(parse("12 500 kr")) == 12500
    assert num(parse("12500kr")) == 12500
    assert num(parse("12 500,50 Kr")) == 12500.5

  def test_rejects_non_amounts(self) -> None:
    parse = money("parse_amount_term")
    for value in ["Testbrand", "26-27", "14000,123", "", "kr", "12 500 kronor"]:
      assert parse(value) is None, value


@MONEY_AT_PIN
class TestFormatAmountInput:
  def test_writes_two_decimals_with_a_decimal_comma_and_no_grouping(self) -> None:
    fmt = money("format_amount_input")
    assert fmt(1234.5) == "1234,50"
    assert fmt(1234567.891) == "1234567,89"
    assert fmt(-12.3) == "-12,30"
    assert fmt(0) == "0,00"

  def test_writes_a_dot_for_number_inputs(self) -> None:
    assert money("format_amount_input")(1234.5, ".") == "1234.50"

  def test_rounds_with_round_ore_where_to_fixed_rounds_the_half_down(self) -> None:
    fmt = money("format_amount_input")
    assert f"{1.005:.2f}" == "1.00"  # (1.005).toFixed(2)
    assert fmt(1.005, ".") == "1.01"
    assert fmt(10.075) == "10,08"

  def test_never_writes_a_negative_zero(self) -> None:
    fmt = money("format_amount_input")
    assert fmt(-0.0) == "0,00"
    assert fmt(-0.001) == "0,00"

  def test_round_trips_through_parse_amount_input(self) -> None:
    fmt, parse = money("format_amount_input"), money("parse_amount_input")
    for n in (0, 1, 0.5, 1.01, 12345.67, -9876.54, 1234567.89):
      assert num(parse(fmt(n))) == n
      assert num(parse(fmt(n, "."))) == n


@MONEY_AT_PIN
class TestInferDecimalMark:
  """crm#1528."""

  def test_reads_the_mark_from_any_cell_that_cannot_be_a_thousands_grouping(self) -> None:
    infer = money("infer_decimal_mark")
    assert infer(["-349.000", "1422.190"]) == "."
    assert infer(["349.000", "12.5"]) == "."
    assert infer(["-349,00", "1 234,56"]) == ","
    assert infer(["1.234,56"]) == ","
    assert infer(["1,234.56"]) == "."

  def test_decides_nothing_from_ambiguous_empty_or_non_numeric_cells_alone(self) -> None:
    infer = money("infer_decimal_mark")
    assert infer(["349.000", "1.234", "12"]) is None
    assert infer(["", None, None, "abc", "-"]) is None

  def test_decides_nothing_when_the_cells_contradict_each_other(self) -> None:
    assert money("infer_decimal_mark")(["12.50", "12,50"]) is None


@MONEY_AT_PIN
class TestParseSwedishAmountWithAKnownDecimalMark:
  """crm#1528."""

  def test_without_a_mark_keeps_the_per_cell_reading_a_dot_grouped_cell_is_thousands(self) -> None:
    parse = money("parse_swedish_amount")
    assert num(parse("349.000")) == 349000
    assert num(parse("1.234")) == 1234

  def test_with_a_dot_mark_reads_the_dot_as_the_decimal_and_a_comma_only_as_grouping(self) -> None:
    parse = money("parse_swedish_amount")
    assert num(parse("349.000", ".")) == 349
    assert num(parse("-5000.000", ".")) == -5000
    assert num(parse("0.500", ".")) == 0.5
    assert num(parse("1,234.56", ".")) == 1234.56
    assert num(parse("1,234", ".")) == 1234
    assert num(parse("−349.000 kr", ".")) == -349
    assert parse("1.234.567", ".") is None
    assert parse("12,50", ".") is None

  def test_reads_an_em_dash_as_a_minus_and_a_dash_alone_as_no_amount(self) -> None:
    parse = money("parse_swedish_amount")
    assert num(parse("—250,50", ",")) == -250.5
    assert parse("—", ",") is None

  def test_with_a_comma_mark_reads_the_dot_only_as_grouping(self) -> None:
    parse = money("parse_swedish_amount")
    assert num(parse("1.234", ",")) == 1234
    assert num(parse("1.234,56", ",")) == 1234.56
    assert num(parse("-349,00", ",")) == -349
    assert parse("12.50", ",") is None
