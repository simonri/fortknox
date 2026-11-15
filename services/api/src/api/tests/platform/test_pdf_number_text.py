"""Port of src/lib/pdf/__tests__/number-text.test.ts. `(-4684.24).toLocaleString('sv-SE', {minimumFractionDigits:
2})` is api.common.format.intl_decimal, pinned against Node by the intl_decimal parity fixture."""

from api.common.format import intl_decimal
from api.common.pdf.number_text import UNICODE_MINUS, pdf_number_text, pdf_text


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
