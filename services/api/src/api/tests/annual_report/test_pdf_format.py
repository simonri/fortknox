"""src/lib/bokslut/arsredovisning/__tests__/pdf-format.test.ts."""

import pytest
from api.annual_report.pdf_format import format_note_kronor, format_pdf_kronor

# From code points, so no editor can normalise them.
NBSP = chr(0x00A0)
MINUS = chr(0x2212)


class TestFormatPdfKronor:
  def test_formats_a_loss_with_an_ascii_hyphen_minus(self) -> None:
    assert format_pdf_kronor("-4684.24") == f"-4{NBSP}684"

  def test_groups_positive_amounts(self) -> None:
    assert format_pdf_kronor("1234567.89") == f"1{NBSP}234{NBSP}568"

  def test_groups_with_u00a0_never_u202f(self) -> None:
    assert format_pdf_kronor(-9876543) == f"-9{NBSP}876{NBSP}543"

  def test_rounds_to_whole_kronor_and_never_renders_a_negative_zero(self) -> None:
    assert [format_pdf_kronor(amount) for amount in ("-0.4", "-0.6", 0)] == ["0", "-1", "0"]

  @pytest.mark.parametrize("amount", ["-1", "-999", "-1000", "-4684.24", "-1000000.5"])
  def test_always_uses_the_ascii_hyphen_for_negative_amounts(self, amount: str) -> None:
    out = format_pdf_kronor(amount)
    assert MINUS not in out
    assert out.startswith("-")


class TestFormatNoteKronor:
  def test_signs_a_negative_amount_with_u2212(self) -> None:
    assert format_note_kronor("-4684.24") == f"{MINUS}4{NBSP}684"

  def test_writes_a_positive_amount_and_a_zero_without_a_sign(self) -> None:
    assert format_note_kronor("1234567.89") == f"1{NBSP}234{NBSP}568"
    assert format_note_kronor("-0.4") == "0"
