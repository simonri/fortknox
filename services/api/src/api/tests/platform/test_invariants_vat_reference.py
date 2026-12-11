"""Port of src/lib/invariants/__tests__/vat-number.test.ts, and the cases reference-number.ts names in its comments
(the file has no test of its own at the pin)."""

from api.common.invariants.reference_number import description_mentions_reference, normalize_ocr_reference
from api.common.invariants.vat_number import compact_vat_number, is_malformed_eu_vat_number


class TestIsMalformedEuVatNumber:
  def test_flags_an_eu_prefix_whose_national_part_is_not_that_states_vat_number(self) -> None:
    # A US seller's VAT-code label printed beside its tax line, read as a Swedish VAT number.
    assert is_malformed_eu_vat_number("SESL000D") is True
    # An organisationsnummer with SE in front: a Swedish VAT number is SE + 12 digits.
    assert is_malformed_eu_vat_number("SE5566778899") is True
    assert is_malformed_eu_vat_number("DE12345") is True
    assert is_malformed_eu_vat_number("SE") is True

  def test_accepts_real_numbers_however_they_are_printed(self) -> None:
    assert is_malformed_eu_vat_number("SE556012579001") is False
    assert is_malformed_eu_vat_number("se 5560 1257 9001") is False
    assert is_malformed_eu_vat_number("SE556012-579001") is False
    assert is_malformed_eu_vat_number("SESE556012579001") is False
    assert is_malformed_eu_vat_number("DE811234567") is False
    assert is_malformed_eu_vat_number("IE3668997OH") is False
    assert is_malformed_eu_vat_number("NL123456789B01") is False
    assert is_malformed_eu_vat_number("EL094014201") is False
    assert is_malformed_eu_vat_number("GR094014201") is False

  def test_does_not_judge_a_prefix_it_has_no_format_for_or_no_value(self) -> None:
    assert is_malformed_eu_vat_number("GB123456789") is False
    assert is_malformed_eu_vat_number("NO923609016MVA") is False
    assert is_malformed_eu_vat_number("XI123456789") is False
    assert is_malformed_eu_vat_number("556012579001") is False
    assert is_malformed_eu_vat_number(None) is False
    assert is_malformed_eu_vat_number("") is False

  def test_compacts_separators_and_a_prefix_printed_twice(self) -> None:
    assert compact_vat_number("SE 5560.1257-9001") == "SE556012579001"
    assert compact_vat_number("SESE556012579001") == "SE556012579001"
    assert compact_vat_number("SESL000D") == "SESL000D"

  def test_a_non_ascii_digit_is_not_a_digit(self) -> None:
    # JS `\d` without the u flag is ASCII; Python's is Unicode.
    assert is_malformed_eu_vat_number("SE55601257900١") is True


class TestReferenceNumber:
  def test_normalizes_to_the_digits(self) -> None:
    assert normalize_ocr_reference("2026-0042") == "20260042"
    assert normalize_ocr_reference("2026 0042") == "20260042"
    assert normalize_ocr_reference("2026/0042") == "20260042"
    assert normalize_ocr_reference(None) == ""
    assert normalize_ocr_reference("") == ""

  def test_a_non_ascii_digit_is_not_a_digit(self) -> None:
    assert normalize_ocr_reference("12١34") == "1234"

  def test_a_reference_inside_a_longer_digit_run_is_not_mentioned(self) -> None:
    assert description_mentions_reference("Levbet Tele2 (1814)", 14) is False
    assert description_mentions_reference("2026-05-11", 26) is False

  def test_whitespace_next_to_the_reference_separates_it(self) -> None:
    assert description_mentions_reference("Faktura 1234 2026-03-01", "1234") is True

  def test_whitespace_inside_the_reference_does_not_count(self) -> None:
    assert description_mentions_reference("OCR 1234 5678", "12345678") is True
    assert description_mentions_reference("OCR 12345678", "1234 5678") is True

  def test_answers_false_without_a_description_a_reference_or_with_a_one_character_one(self) -> None:
    assert description_mentions_reference(None, "1234") is False
    assert description_mentions_reference("Faktura 1234", None) is False
    assert description_mentions_reference("Faktura 7", 7) is False

  def test_matches_letters_case_insensitively_and_escapes_regex_characters(self) -> None:
    assert description_mentions_reference("Betalning INV-26.A", "inv-26.a") is True
    assert description_mentions_reference("Betalning INVX26XA", "inv-26.a") is False
