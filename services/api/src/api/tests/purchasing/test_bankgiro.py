"""Ports of src/lib/bankgiro/__tests__/luhn.test.ts (45 cases) and account-number.test.ts (15 cases and one per
end of each documented clearing range, 108), purchasing.api.03."""

from itertools import count
from typing import Literal

import pytest
from api.payment_files.account_number import has_swedish_account_checksum_rule, validate_swedish_account_checksum
from api.payment_files.luhn import (
  format_bankgiro_number,
  format_plusgiro_number,
  generate_length_digit_ocr_reference,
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


class TestGenerateLengthDigitOcrReference:
  """Bankgirot, "Bankgiro Inbetalningar Användarmanual" (oktober 2023), 5.2.1-5.2.3."""

  def test_puts_the_whole_length_before_the_check_digit(self) -> None:
    assert generate_length_digit_ocr_reference("316") == "31658"

  def test_reproduces_the_manuals_worked_reference(self) -> None:
    assert generate_length_digit_ocr_reference("123456") == "12345682"
    assert validate_ocr_reference("12345682") is True

  def test_writes_only_the_last_digit_of_a_length_of_ten_or_more(self) -> None:
    # 8 digits + length digit + check digit = 10 positions: length digit 0.
    ocr = generate_length_digit_ocr_reference("2026-0042")
    assert ocr is not None
    assert len(ocr) == 10
    assert ocr[:9] == "202600420"
    assert validate_ocr_reference(ocr) is True
    # 23 digits reach the 25-position maximum: length digit 5.
    longest = generate_length_digit_ocr_reference("1" * 23)
    assert longest is not None
    assert len(longest) == 25
    assert longest[23] == "5"
    assert validate_ocr_reference(longest) is True

  def test_declines_a_number_without_digits_or_longer_than_a_reference_part_may_be(self) -> None:
    assert generate_length_digit_ocr_reference("ABC") is None
    assert generate_length_digit_ocr_reference("1" * 24) is None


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

  @pytest.mark.parametrize("clearing", ["9999", "2200", "9010", "9800"])
  def test_returns_unknown_for_a_clearing_the_document_does_not_list(self, clearing: str) -> None:
    assert validate_swedish_account_checksum(clearing, "1234567") == "unknown"

  def test_returns_unknown_when_nothing_usable_is_entered(self) -> None:
    assert validate_swedish_account_checksum("", "") == "unknown"
    assert validate_swedish_account_checksum("7000", "") == "unknown"
    assert validate_swedish_account_checksum("12", "1234567") == "unknown"

  def test_returns_unknown_when_the_account_is_too_long_for_a_type_1_bank(self) -> None:
    assert validate_swedish_account_checksum("5000", "12345678901") == "unknown"


class TestHasSwedishAccountChecksumRule:
  @pytest.mark.parametrize("clearing", ["1100", "3300", "3400", "3410", "5000", "6000", "7000", "8169", "8169-5", "9020", "9400", "9500"])
  def test_knows_the_banks_in_the_rule_table(self, clearing: str) -> None:
    assert has_swedish_account_checksum_rule(clearing) is True

  @pytest.mark.parametrize("clearing", ["2200", "9010", "9800", "12", "", None])
  def test_has_no_rule_for_banks_outside_the_table_or_a_clearing_that_is_too_short(self, clearing: str | None) -> None:
    assert has_swedish_account_checksum_rule(clearing) is False

  def test_tells_a_wrong_length_at_a_known_bank_from_a_bank_without_a_rule(self) -> None:
    assert validate_swedish_account_checksum("5000", "12345678") == "unknown"
    assert has_swedish_account_checksum_rule("5000") is True
    assert validate_swedish_account_checksum("9010", "1234567") == "unknown"
    assert has_swedish_account_checksum_rule("9010") is False


# Bankgirot, "Bankernas kontonummer / Bank Account Numbers in Swedish Banks", 2024-02-22: every range of its Type 1 and
# Type 2 tables, with its comment.
_DOCUMENT_RANGES: tuple[tuple[str, str, Literal[1, 2], Literal[1, 2, 3]], ...] = (
  ("9660", "9669", 1, 2),  # Svea Bank
  ("9580", "9589", 1, 1),  # Aion Bank
  ("9550", "9569", 1, 2),  # Avanza Bank
  ("9680", "9689", 1, 1),  # BlueStep Finans
  ("9470", "9479", 1, 2),  # BNP Paribas
  ("9040", "9049", 1, 2),  # Citibank
  ("1200", "1399", 1, 1),  # Danske Bank
  ("2400", "2499", 1, 1),  # Danske Bank
  ("9190", "9199", 1, 2),  # DNB Bank
  ("9260", "9269", 1, 2),  # DNB Bank
  ("9700", "9709", 1, 2),  # Ekobanken
  ("9590", "9599", 1, 2),  # Erik Penser
  ("9270", "9279", 1, 1),  # ICA Banken
  ("9170", "9179", 1, 1),  # IKANO Bank
  ("9670", "9679", 1, 2),  # JAK Medlemsbank
  ("9780", "9789", 1, 2),  # Klarna Bank
  ("9390", "9399", 1, 2),  # Landshypotek
  ("9710", "9719", 1, 2),  # Lunar Bank
  ("9630", "9639", 1, 1),  # Lån & Spar Bank
  ("3400", "3409", 1, 1),  # Länsförsäkringar Bank
  ("9020", "9029", 1, 2),  # Länsförsäkringar Bank
  ("9060", "9069", 1, 1),  # Länsförsäkringar Bank
  ("9230", "9239", 1, 1),  # Marginalen Bank
  ("9070", "9079", 1, 1),  # Multitude Bank
  ("9640", "9649", 1, 2),  # NOBA Bank Group
  ("1100", "1199", 1, 1),  # Nordea
  ("1400", "2099", 1, 1),  # Nordea
  ("3000", "3299", 1, 1),  # Nordea (3000-3399 except 3300)
  ("3301", "3399", 1, 1),  # Nordea
  ("3410", "3781", 1, 1),  # Nordea (3410-3999 except 3782)
  ("3783", "3999", 1, 1),  # Nordea
  ("4000", "4999", 1, 2),  # Nordea
  ("9100", "9109", 1, 2),  # Nordnet Bank
  ("9750", "9759", 1, 2),  # Northmill Bank
  ("9280", "9289", 1, 1),  # Resurs Bank
  ("9880", "9889", 1, 2),  # Riksgälden
  ("9460", "9469", 1, 1),  # Santander Consumer Bank
  ("9250", "9259", 1, 1),  # SBAB
  ("5000", "5999", 1, 1),  # SEB
  ("9120", "9124", 1, 1),  # SEB
  ("9130", "9149", 1, 1),  # SEB
  ("9150", "9169", 1, 2),  # Skandiabanken
  ("7000", "7999", 1, 1),  # Swedbank
  ("2300", "2399", 1, 2),  # Ålandsbanken
  ("9180", "9189", 2, 1),  # Danske Bank
  ("6000", "6999", 2, 2),  # Handelsbanken
  ("9500", "9549", 2, 3),  # Nordea/Plusgirot
  ("9960", "9969", 2, 3),  # Nordea/Plusgirot
  ("3300", "3300", 2, 1),  # Nordea personkonto
  ("3782", "3782", 2, 1),  # Nordea personkonto
  ("9890", "9899", 2, 1),  # Riksgälden
  ("9570", "9579", 2, 1),  # Sparbanken Syd
  ("8000", "8999", 2, 3),  # Swedbank
  ("9300", "9329", 2, 1),  # Swedbank (f.d. Sparbanken Öresund)
  ("9330", "9349", 2, 1),  # Swedbank (f.d. Sparbanken Öresund)
)
_RANGE_ENDS = [(clearing, kind, comment) for low, high, kind, comment in _DOCUMENT_RANGES for clearing in dict.fromkeys((low, high))]


def _mod11_sum(digits: str) -> int:
  """The document's 11-modul, written out independently of the code under test: the last digit weighs 1, the one before
  2, up to 10, then 1, 2, ... again from the 11th digit from the end."""
  return sum(int(d) * (i % 10 + 1) for i, d in enumerate(reversed(digits)))


def _mod11_complete(payload: str) -> str | None:
  """The payload with its 11-modul check digit, or None when that would be 10 (unusable)."""
  check = (11 - _mod11_sum(payload + "0") % 11) % 11
  return None if check == 10 else payload + str(check)


def _account_by_rule(clearing: str, kind: int, comment: int) -> str:
  """A synthetic account that passes the rule of `comment` at `clearing`, built from the document's text."""
  if kind == 1:
    # Comment 1 weighs the clearing without its first digit, comment 2 the whole clearing; both with the 7 account digits.
    weighed = clearing[1:] if comment == 1 else clearing
    return next(done[len(weighed) :] for base in count(123456) if (done := _mod11_complete(f"{weighed}{base}")))
  if comment == 2:
    return next(done for base in count(12345678) if (done := _mod11_complete(str(base))))
  # Comments 1 and 3: 10-modul over the account (10 digits for comment 1).
  return _luhn_valid("123456789" if comment == 1 else "1234567")


class TestValidateSwedishAccountChecksumFollowsBankgirot:
  @pytest.mark.parametrize(("clearing", "kind", "comment"), _RANGE_ENDS, ids=[f"{c}: Type {k}, comment {n}" for c, k, n in _RANGE_ENDS])
  def test_range(self, clearing: str, kind: int, comment: int) -> None:
    account = _account_by_rule(clearing, kind, comment)
    wrong = account[:-1] + str((int(account[-1]) + 1) % 10)
    assert validate_swedish_account_checksum(clearing, account) == "valid"
    assert validate_swedish_account_checksum(clearing, wrong) == "invalid"
    assert has_swedish_account_checksum_rule(clearing) is True

  def test_tells_comment_1_from_comment_2(self) -> None:
    # An account built by the other comment's rule fails at the same clearing.
    assert validate_swedish_account_checksum("9270", _account_by_rule("9270", 1, 2)) == "invalid"  # ICA Banken, comment 1
    assert validate_swedish_account_checksum("9550", _account_by_rule("9550", 1, 1)) == "invalid"  # Avanza Bank, comment 2

  def test_accepts_a_handelsbanken_9_digit_account_by_11_modul_not_by_10_modul(self) -> None:
    # 123456789: 1*9 + 2*8 + 3*7 + 4*6 + 5*5 + 6*4 + 7*3 + 8*2 + 9*1 = 165 = 11 * 15.
    assert validate_swedish_account_checksum("6682", "123456789") == "valid"
    assert validate_swedish_account_checksum("6682", "123456780") == "invalid"
    # A 9-digit account with a leading zero, typed with or without it.
    leading_zero = _mod11_complete("07654321")
    assert leading_zero is not None
    assert validate_swedish_account_checksum("6682", leading_zero) == "valid"
    assert validate_swedish_account_checksum("6682", leading_zero[1:]) == "valid"

  def test_checks_the_fifth_digit_of_a_5_digit_swedbank_clearing_by_10_modul_and_only_there(self) -> None:
    account = _luhn_valid("1234567")
    assert validate_swedish_account_checksum("8327-9", account) == "valid"
    assert validate_swedish_account_checksum("8327-8", account) == "invalid"
    # Plusgirot shares comment 3 but has no 5-digit clearing to check.
    assert validate_swedish_account_checksum("9500", account) == "valid"


class TestJsSemantics:
  """Python-only: the JS character classes the TS relied on, which the parity fixtures also sweep."""

  def test_non_ascii_digits_are_not_digits(self) -> None:
    assert validate_bankgiro_number("991234٦") is False
    assert luhn_validate("1٨") is False
    assert generate_ocr_reference("１２") == "１２"

  def test_js_whitespace_separates_and_other_whitespace_does_not(self) -> None:
    assert validate_bankgiro_number("991﻿2346") is True
    assert validate_bankgiro_number("991\u00852346") is False
