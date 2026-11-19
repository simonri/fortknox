"""Port of src/lib/payments/__tests__/swish.test.ts (13 cases): normaliseSwish, isValidSwish and buildSwishQrPayload
(api.transactions.payments.swish). The browser copy apps/web/src/lib/payments/swish.ts runs the same file as vitest."""

from api.transactions.payments.swish import build_swish_qr_payload, is_valid_swish, normalise_swish


class TestNormaliseSwish:
  def test_strips_whitespace_and_hyphens(self) -> None:
    assert normalise_swish("123 456 78 90") == "1234567890"
    assert normalise_swish("070-123 45 67") == "0701234567"
    assert normalise_swish("  1234567890  ") == "1234567890"

  def test_returns_empty_string_for_null_undefined_empty(self) -> None:
    assert normalise_swish(None) == ""
    assert normalise_swish("") == ""


class TestIsValidSwish:
  def test_accepts_swish_foretag_numbers(self) -> None:
    assert is_valid_swish("1234567890") is True
    assert is_valid_swish("1230000000") is True

  def test_accepts_swedish_mobile_numbers(self) -> None:
    assert is_valid_swish("0701234567") is True
    assert is_valid_swish("0700000000") is True

  def test_accepts_empty_string_for_clearing_the_field(self) -> None:
    assert is_valid_swish("") is True

  def test_rejects_non_conforming_numbers(self) -> None:
    assert is_valid_swish("0123456789") is False
    assert is_valid_swish("1239") is False
    assert is_valid_swish("12345678901") is False
    assert is_valid_swish("123abc4567") is False

  def test_rejects_non_ascii_digits(self) -> None:
    """JS `\\d` is ASCII: Arabic-Indic digits are not a Swish number (not in the TS file; pins the regex port)."""
    assert is_valid_swish("123٤٥٦٧٨٩٠") is False


class TestBuildSwishQrPayload:
  def test_builds_a_fully_locked_type_c_payload_for_a_swish_foretag_number(self) -> None:
    assert build_swish_qr_payload("1234567890", 1250, "Faktura 100") == "C1234567890;1250.00;Faktura 100;0"

  def test_works_for_a_mobile_number_payee_with_the_same_syntax(self) -> None:
    assert build_swish_qr_payload("0701234567", 99.5, "F-1") == "C0701234567;99.50;F-1;0"

  def test_normalises_spaces_hyphens_in_the_number(self) -> None:
    assert build_swish_qr_payload("123 456 78 90", 10, "x") == "C1234567890;10.00;x;0"

  def test_strips_the_field_delimiter_from_the_message_and_trims_it(self) -> None:
    assert build_swish_qr_payload("1234567890", 10, " a;b ") == "C1234567890;10.00;a b;0"

  def test_formats_the_amount_with_two_decimals(self) -> None:
    assert build_swish_qr_payload("1234567890", 100, "x") == "C1234567890;100.00;x;0"
    assert build_swish_qr_payload("1234567890", 1234.5, "x") == "C1234567890;1234.50;x;0"

  def test_returns_null_for_an_invalid_or_empty_number(self) -> None:
    assert build_swish_qr_payload("12345", 10, "x") is None
    assert build_swish_qr_payload("", 10, "x") is None
    assert build_swish_qr_payload(None, 10, "x") is None

  def test_returns_null_for_a_non_positive_amount(self) -> None:
    assert build_swish_qr_payload("1234567890", 0, "x") is None
    assert build_swish_qr_payload("1234567890", -5, "x") is None
