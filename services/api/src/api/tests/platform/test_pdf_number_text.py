"""Port of src/lib/pdf/__tests__/number-text.test.ts. `(-4684.24).toLocaleString('sv-SE', {minimumFractionDigits:
2})` is api.common.format.intl_decimal, pinned against Node by the intl_decimal parity fixture."""

import re
from decimal import Decimal

from api.common.format import intl_decimal
from api.common.pdf.number_text import UNICODE_MINUS, pdf_amount, pdf_number_text, pdf_text, pdf_text_deep


class TestPdfNumberText:
  def test_maps_every_u2212_to_the_ascii_hyphen_minus(self) -> None:
    formatted = intl_decimal(-4684.24, minimum_fraction_digits=2)
    assert UNICODE_MINUS in formatted
    safe = pdf_number_text(formatted)
    assert UNICODE_MINUS not in safe
    assert safe.startswith("-4")
    assert pdf_number_text(f"{UNICODE_MINUS}1 {UNICODE_MINUS}2") == "-1 -2"

  def test_prints_a_negative_zero_unsigned(self) -> None:
    assert pdf_number_text(intl_decimal(-0.0)) == "0"
    assert pdf_number_text(f"{UNICODE_MINUS}0,00") == "0,00"
    assert pdf_number_text("-0.00") == "0.00"
    # A real small negative keeps its sign.
    assert pdf_number_text(f"{UNICODE_MINUS}0,01") == "-0,01"

  def test_leaves_text_without_a_minus_sign_untouched(self) -> None:
    assert pdf_number_text("20 316") == "20 316"
    assert pdf_number_text("") == ""


class TestPdfText:
  def test_maps_every_u2212_in_free_text_to_the_ascii_hyphen_minus(self) -> None:
    assert pdf_text(f"bruttolön {UNICODE_MINUS} skatt {UNICODE_MINUS} nettoavdrag") == "bruttolön - skatt - nettoavdrag"
    assert pdf_text(f"{UNICODE_MINUS}(full lön {UNICODE_MINUS} sjuklön + karensavdrag)") == "-(full lön - sjuklön + karensavdrag)"

  def test_does_not_treat_the_text_as_a_number(self) -> None:
    # A formula that happens to start with "-0" keeps its sign.
    assert pdf_text(f"{UNICODE_MINUS}0,5 × lön") == "-0,5 × lön"
    assert pdf_text("grundlön + tillägg") == "grundlön + tillägg"
    assert pdf_text("") == ""

  def test_negative_zero_rule_is_anchored_at_the_end_of_input(self) -> None:
    # Regression: JS `$` is the end of input, so "-0,00\n" is not a negative zero (Python's `$` would match it).
    assert pdf_number_text("-0,00\n") == "-0,00\n"


class TestPdfTextDeep:
  def test_maps_u2212_in_every_string_of_nested_report_data_and_leaves_the_rest_as_it_was(self) -> None:
    data = {
      "text": f"förlust {UNICODE_MINUS}1 250 kr",
      "amount": -1250,
      "missing": None,
      "flag": True,
      "notes": [{"number": 1, "body": f"{UNICODE_MINUS}3 kr", "tags": [f"a{UNICODE_MINUS}b"]}],
    }
    assert pdf_text_deep(data) == {
      "text": "förlust -1 250 kr",
      "amount": -1250,
      "missing": None,
      "flag": True,
      "notes": [{"number": 1, "body": "-3 kr", "tags": ["a-b"]}],
    }

  def test_returns_a_copy_the_data_it_was_given_keeps_its_text(self) -> None:
    data = {"text": f"{UNICODE_MINUS}1", "rows": [f"{UNICODE_MINUS}2"]}
    safe = pdf_text_deep(data)
    assert safe is not data
    assert data["text"] == f"{UNICODE_MINUS}1"
    assert data["rows"][0] == f"{UNICODE_MINUS}2"


class TestPdfAmount:
  # The PDF templates that used to inline this Intl call now share it, so the contract they print by is pinned here.
  # The arguments are JS numbers: the Decimal of the double's shortest repr, as the parity fixtures pass them.
  def test_prints_two_decimals_with_sv_se_grouping_and_an_ascii_minus(self) -> None:
    assert re.fullmatch(r"1\s234,50", pdf_amount(Decimal("1234.5")))
    assert pdf_amount(Decimal(-50)) == "-50,00"
    assert re.fullmatch(r"-1\s234,50", pdf_amount(Decimal("-1234.5")))
    assert pdf_amount(Decimal(0)) == "0,00"
    assert UNICODE_MINUS not in pdf_amount(Decimal("-1234.5"))

  def test_prints_a_negative_zero_and_sub_ore_noise_unsigned(self) -> None:
    assert pdf_amount(Decimal("-0")) == "0,00"
    assert pdf_amount(Decimal("-0.004")) == "0,00"
    assert pdf_amount(Decimal("-0.005")) == "-0,01"

  def test_is_the_same_text_as_pdf_number_text_over_the_sv_se_two_decimal_format(self) -> None:
    for n in ("0", "-0", "1.005", "-1.005", "2.675", "-2.675", "1000000000.5", "-0.001", "18563", "-18563.456"):
      intl = intl_decimal(Decimal(n), locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)
      assert pdf_amount(Decimal(n)) == pdf_number_text(intl)
