"""Ports of src/lib/bankgiro/__tests__/luhn.test.ts (41 cases) and account-number.test.ts (9 cases), purchasing.api.03."""

from api.payment_files.account_number import validate_swedish_account_checksum
from api.payment_files.luhn import (
  format_bankgiro_number,
  format_plusgiro_number,
  generate_ocr_reference,
  luhn_check_digit,
  luhn_validate,
  validate_bankgiro_number,
  validate_ocr_reference,
  validate_plusgiro_number,
)

# ── Luhn core ─────────────────────────────────────────────────────────────────────────────────────────────────────


class TestLuhnCheckDigit:
  def test_calculates_check_digit_for_bankgiro_991_2346(self) -> None:
    assert luhn_check_digit("991234") == 6

  def test_calculates_check_digit_for_bankgiro_5555_5551(self) -> None:
    assert luhn_check_digit("5555555") == 1

  def test_returns_0_when_sum_is_already_a_multiple_of_10(self) -> None:
    assert luhn_check_digit("0") == 0


class TestLuhnValidate:
  def test_validates_correct_numbers(self) -> None:
    assert luhn_validate("9912346") is True
    assert luhn_validate("55555551") is True

  def test_rejects_incorrect_check_digits(self) -> None:
    assert luhn_validate("9912345") is False
    assert luhn_validate("55555552") is False

  def test_rejects_single_digit_input(self) -> None:
    assert luhn_validate("5") is False


# ── Bankgiro ──────────────────────────────────────────────────────────────────────────────────────────────────────


class TestValidateBankgiroNumber:
  def test_validates_7_digit_bankgiro_with_hyphen(self) -> None:
    assert validate_bankgiro_number("991-2346") is True

  def test_validates_8_digit_bankgiro_with_hyphen(self) -> None:
    assert validate_bankgiro_number("5555-5551") is True

  def test_validates_raw_digits_without_hyphen(self) -> None:
    assert validate_bankgiro_number("9912346") is True
    assert validate_bankgiro_number("55555551") is True

  def test_rejects_wrong_check_digit(self) -> None:
    assert validate_bankgiro_number("991-2345") is False

  def test_rejects_wrong_length(self) -> None:
    assert validate_bankgiro_number("12345") is False
    assert validate_bankgiro_number("123456789") is False

  def test_rejects_non_numeric_input(self) -> None:
    assert validate_bankgiro_number("abc-defg") is False

  def test_handles_spaces(self) -> None:
    assert validate_bankgiro_number("991 2346") is True


class TestFormatBankgiroNumber:
  def test_formats_7_digit_as_xxx_xxxx(self) -> None:
    assert format_bankgiro_number("9912346") == "991-2346"

  def test_formats_8_digit_as_xxxx_xxxx(self) -> None:
    assert format_bankgiro_number("55555551") == "5555-5551"

  def test_handles_already_formatted_input(self) -> None:
    assert format_bankgiro_number("991-2346") == "991-2346"

  def test_returns_input_unchanged_for_invalid_lengths(self) -> None:
    assert format_bankgiro_number("12345") == "12345"


# ── Plusgiro ──────────────────────────────────────────────────────────────────────────────────────────────────────


class TestValidatePlusgiroNumber:
  def test_validates_plusgiro_with_hyphen(self) -> None:
    # 4567 -> Luhn check digit 4 -> "4567-4"
    assert validate_plusgiro_number("4567-4") is True

  def test_validates_raw_digits_without_hyphen(self) -> None:
    assert validate_plusgiro_number("45674") is True
    assert validate_plusgiro_number("1234566") is True

  def test_validates_short_2_digit_plusgiro(self) -> None:
    # "0" -> check digit 0 -> "00"
    assert validate_plusgiro_number("00") is True

  def test_validates_full_8_digit_plusgiro(self) -> None:
    assert validate_plusgiro_number("55555551") is True

  def test_rejects_wrong_check_digit(self) -> None:
    assert validate_plusgiro_number("4567-5") is False

  def test_rejects_too_long_more_than_8_digits(self) -> None:
    assert validate_plusgiro_number("123456789") is False

  def test_rejects_single_digit_input(self) -> None:
    assert validate_plusgiro_number("5") is False

  def test_rejects_non_numeric_input(self) -> None:
    assert validate_plusgiro_number("abc-d") is False

  def test_handles_spaces(self) -> None:
    assert validate_plusgiro_number("4567 4") is True


class TestFormatPlusgiroNumber:
  def test_places_hyphen_before_the_check_digit(self) -> None:
    assert format_plusgiro_number("45674") == "4567-4"

  def test_formats_8_digit_as_xxxxxxx_x(self) -> None:
    assert format_plusgiro_number("55555551") == "5555555-1"

  def test_handles_already_formatted_input(self) -> None:
    assert format_plusgiro_number("4567-4") == "4567-4"

  def test_returns_input_unchanged_for_invalid_lengths(self) -> None:
    assert format_plusgiro_number("5") == "5"
    assert format_plusgiro_number("123456789") == "123456789"


# ── OCR reference ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestGenerateOcrReference:
  def test_appends_correct_check_digit_to_numeric_invoice_number(self) -> None:
    ocr = generate_ocr_reference("12345")
    # 12345 -> check digit 5 -> '123455'
    assert ocr == "123455"
    assert validate_ocr_reference(ocr) is True

  def test_strips_non_numeric_characters_from_invoice_number(self) -> None:
    ocr = generate_ocr_reference("INV-2024-001")
    assert ocr == generate_ocr_reference("2024001")
    assert validate_ocr_reference(ocr) is True

  def test_handles_pure_numeric_invoice_numbers(self) -> None:
    ocr = generate_ocr_reference("20240001")
    assert validate_ocr_reference(ocr) is True
    assert len(ocr) == 9

  def test_returns_original_if_no_digits_found(self) -> None:
    assert generate_ocr_reference("ABC") == "ABC"

  def test_returns_original_if_digits_exceed_24_characters(self) -> None:
    long = "1" * 25
    assert generate_ocr_reference(long) == long

  def test_generates_valid_ocr_for_single_digit_invoice_number(self) -> None:
    ocr = generate_ocr_reference("7")
    assert len(ocr) == 2
    assert validate_ocr_reference(ocr) is True


class TestValidateOcrReference:
  def test_validates_correct_ocr(self) -> None:
    assert validate_ocr_reference("123455") is True

  def test_rejects_non_numeric(self) -> None:
    assert validate_ocr_reference("12345a") is False

  def test_rejects_too_short(self) -> None:
    assert validate_ocr_reference("5") is False

  def test_rejects_too_long_more_than_25_digits(self) -> None:
    assert validate_ocr_reference("1" * 26) is False

  def test_rejects_incorrect_check_digit(self) -> None:
    assert validate_ocr_reference("123459") is False


# ── account-number.ts ─────────────────────────────────────────────────────────────────────────────────────────────


def _luhn_valid(prefix: str) -> str:
  """A mod10 (Luhn) valid number: the prefix and its check digit."""
  return prefix + str(luhn_check_digit(prefix))


def _first_valid_account(clearing: str, base: str) -> str | None:
  """Brute-force the account whose last digit makes the pair check out."""
  for d in range(10):
    account = base + str(d)
    if validate_swedish_account_checksum(clearing, account) == "valid":
      return account
  return None


class TestValidateSwedishAccountChecksum:
  def test_accepts_the_real_forex_example_type_1_mod11(self) -> None:
    # Anchors the mod11 algorithm + Type 1 comment 1 against a real, published valid account (Forex Bank).
    assert validate_swedish_account_checksum("9420", "4172385") == "valid"

  def test_rejects_the_forex_example_with_one_digit_changed(self) -> None:
    assert validate_swedish_account_checksum("9420", "4172386") == "invalid"

  def test_accepts_a_swedbank_clearing_written_with_a_hyphen(self) -> None:
    account = _first_valid_account("7000", "123456")
    assert account is not None
    assert validate_swedish_account_checksum("7000", account) == "valid"

  def test_validates_handelsbanken_type_2_mod11_9_digit_account(self) -> None:
    account = _first_valid_account("6000", "12345678")
    assert account is not None
    # A different final digit must not also validate.
    wrong = account[:-1] + str((int(account[-1]) + 1) % 10)
    assert validate_swedish_account_checksum("6000", wrong) == "invalid"

  def test_validates_a_nordea_personkonto_3300_type_2_mod10_10_digit(self) -> None:
    account = _luhn_valid("123456789")
    assert validate_swedish_account_checksum("3300", account) == "valid"
    assert validate_swedish_account_checksum("3300", account[:-1] + "0") == ("valid" if int(account[-1]) == 0 else "invalid")

  def test_validates_a_swedbank_8xxx_account_type_2_mod10(self) -> None:
    account = _luhn_valid("1234567")
    assert validate_swedish_account_checksum("8000", account) == "valid"

  def test_returns_unknown_for_an_unmapped_clearing_rather_than_guessing(self) -> None:
    assert validate_swedish_account_checksum("9999", "1234567") == "unknown"
    # The 3300-3409 gap (Länsförsäkringar etc.) is deliberately unmapped.
    assert validate_swedish_account_checksum("3405", "1234567") == "unknown"

  def test_returns_unknown_when_nothing_usable_is_entered(self) -> None:
    assert validate_swedish_account_checksum("", "") == "unknown"
    assert validate_swedish_account_checksum("7000", "") == "unknown"
    assert validate_swedish_account_checksum("12", "1234567") == "unknown"

  def test_returns_unknown_when_the_account_is_too_long_for_a_type_1_bank(self) -> None:
    assert validate_swedish_account_checksum("5000", "12345678901") == "unknown"


class TestJsSemantics:
  """Python-only: the JS character classes the TS relied on, which the parity fixtures also sweep."""

  def test_non_ascii_digits_are_not_digits(self) -> None:
    assert validate_bankgiro_number("991234٦") is False
    assert luhn_validate("1٨") is False
    assert generate_ocr_reference("１２") == "１２"

  def test_js_whitespace_separates_and_other_whitespace_does_not(self) -> None:
    assert validate_bankgiro_number("991﻿2346") is True
    assert validate_bankgiro_number("991\u00852346") is False
