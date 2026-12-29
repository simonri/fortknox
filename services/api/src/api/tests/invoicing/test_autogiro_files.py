"""Ports of src/lib/invoices/autogiro/__tests__/{rules (8), writer (12), seal (10)}.test.ts and the numbers of
autogiro-fixture.ts: every number is made up, a bankgiro carries a valid Luhn check digit and nothing else."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.invoices.autogiro_records import AutogiroBankAccount, AutogiroFormatError, field
from api.invoices.autogiro_rules import add_banking_days, debit_date_for, debit_reference, normalize_payer_number
from api.invoices.autogiro_seal import key_verification_value, normalise_for_seal, parse_seal_key, seal_autogiro_file, verify_autogiro_seal
from api.invoices.autogiro_writer import (
  AutogiroDebit,
  AutogiroIdentity,
  AutogiroPayee,
  CancelMandate,
  InternetBankAnswer,
  MandateInstruction,
  NewMandate,
  NewMandateOnBankgiro,
  autogiro_file,
  debit_section,
  encode_autogiro_file,
  mandate_section,
)
from api.payment_files.service import format_bankgiro_number
from api.sie.shared.encoding import decode_file_content

PAYEE_BG_DIGITS = "9912346"
PAYER_BG_DIGITS = "5550447"
CUSTOMER_NUMBER = "123456"
BAD_BG = "9912347"

PAYEE = AutogiroPayee(customer_number=CUSTOMER_NUMBER, bankgiro=format_bankgiro_number(PAYEE_BG_DIGITS))
ACCOUNT = AutogiroBankAccount(clearing="5000", number="1234567")
PERSON = AutogiroIdentity("person", "190001010000")
WRITTEN = "2026-10-17"


def mandate(*instructions: MandateInstruction, payee: AutogiroPayee = PAYEE) -> list[str]:
  return mandate_section(payee, WRITTEN, instructions)


def debit(**overrides: Any) -> str:
  values = {"date": "2026-10-30", "payer_number": "1", "amount": 100, "reference": "1", **overrides}
  return debit_section(PAYEE, WRITTEN, [AutogiroDebit(**values)])[1]


class TestNormalizePayerNumber:
  def test_keeps_digits_without_leading_zeros_as_bankgirot_compares_them(self) -> None:
    assert normalize_payer_number("0001234") == "1234"
    assert normalize_payer_number(" 19 90 01-01 ") == "19900101"
    assert normalize_payer_number("0") == "0"

  def test_refuses_what_is_not_1_16_digits(self) -> None:
    for value in ("", "12a4", "12345678901234567", None):
      assert normalize_payer_number(value) is None


class TestAddBankingDays:
  def test_counts_banking_days_after_the_day_skipping_weekends_and_holidays(self) -> None:
    # Friday 2026-10-30 + 1 banking day: Monday 2 November.
    assert add_banking_days("2026-10-30", 1) == "2026-11-02"
    # Wednesday 2026-12-23 + 1: julafton, juldagen, annandag jul and the weekend are skipped.
    assert add_banking_days("2026-12-23", 1) == "2026-12-28"
    assert add_banking_days("2026-11-02", 8) == "2026-11-12"


class TestDebitDateFor:
  def test_debits_on_the_due_date_when_the_customer_has_had_eight_banking_days_of_notice(self) -> None:
    assert debit_date_for(due_date="2026-11-30", notice_date="2026-11-02", today="2026-11-20") == "2026-11-30"

  def test_moves_a_due_date_on_a_weekend_to_the_next_banking_day(self) -> None:
    assert debit_date_for(due_date="2026-11-28", notice_date="2026-11-02", today="2026-11-20") == "2026-11-30"

  def test_never_debits_before_eight_banking_days_after_the_invoice_went_out(self) -> None:
    # Sent Monday 2 November with a 5-day term: the earliest debit is Thursday 12 November.
    assert debit_date_for(due_date="2026-11-07", notice_date="2026-11-02", today="2026-11-03") == "2026-11-12"

  def test_never_debits_before_the_first_banking_day_after_today(self) -> None:
    assert debit_date_for(due_date="2026-11-10", notice_date="2026-10-01", today="2026-11-20") == "2026-11-23"


class TestDebitReference:
  def test_takes_an_ocr_of_2_16_digits_and_nothing_else(self) -> None:
    assert debit_reference("10017") == "10017"
    assert debit_reference("1234567890123456") == "1234567890123456"
    assert debit_reference("12345678901234567") is None
    assert debit_reference("F-1001") is None


class TestMandateSection:
  def test_opens_with_tk01_write_date_autogiro_kundnummer_and_bankgiro_at_the_manual_positions(self) -> None:
    opening = mandate(CancelMandate("1001"))[0]
    assert len(opening) == 80
    assert field(opening, 1, 2) == "01"
    assert field(opening, 3, 10) == "20261017"
    assert field(opening, 11, 18) == "AUTOGIRO"
    assert field(opening, 19, 62) == " " * 44
    assert field(opening, 63, 68) == CUSTOMER_NUMBER
    assert field(opening, 69, 78) == PAYEE_BG_DIGITS.zfill(10)
    assert field(opening, 79, 80) == "  "

  def test_writes_a_new_mandate_on_a_bank_account_with_clearing_account_and_personnummer(self) -> None:
    line = mandate(NewMandate("1001", ACCOUNT, PERSON))[1]
    assert len(line) == 80
    assert field(line, 1, 2) == "04"
    assert field(line, 3, 12) == PAYEE_BG_DIGITS.zfill(10)
    assert field(line, 13, 28) == "1001".zfill(16)
    assert field(line, 29, 32) == "5000"
    assert field(line, 33, 44) == "000001234567"
    assert field(line, 45, 56) == "190001010000"
    assert field(line, 57, 80) == " " * 24

  def test_prefixes_an_organisationsnummer_with_00(self) -> None:
    assert field(mandate(NewMandate("7", ACCOUNT, AutogiroIdentity("organisation", "5566778899")))[1], 45, 56) == "005566778899"

  def test_writes_a_mandate_on_the_payer_bankgiro_with_that_bankgiro_as_payer_number_and_29_80_blank(self) -> None:
    line = mandate(NewMandateOnBankgiro(format_bankgiro_number(PAYER_BG_DIGITS)))[1]
    assert field(line, 1, 2) == "04"
    assert field(line, 13, 28) == PAYER_BG_DIGITS.zfill(16)
    assert field(line, 29, 80) == " " * 52

  def test_answers_an_internet_bank_mandate_blank_in_77_78_approves_av_rejects(self) -> None:
    answers = [mandate(InternetBankAnswer("1001", ACCOUNT, PERSON, approve))[1] for approve in (True, False)]
    assert [field(line, 77, 78) for line in answers] == ["  ", "AV"]

  def test_cancels_a_mandate_with_tk03(self) -> None:
    assert mandate(CancelMandate("1001"))[1] == f"03{PAYEE_BG_DIGITS.zfill(10)}{'1001'.zfill(16)}{' ' * 52}"

  @pytest.mark.parametrize(
    ("instruction", "message"),
    [
      (CancelMandate("1" * 17), "Betalarnummer får vara högst 16 siffror"),
      (CancelMandate("A1"), "Betalarnummer får bara innehålla siffror"),
      (NewMandate("1", AutogiroBankAccount("82149", "1"), PERSON), "Clearingnumret ska vara 4 siffror"),
      (NewMandate("1", ACCOUNT, AutogiroIdentity("person", "0001010000")), "12 siffror"),
      (NewMandateOnBankgiro(BAD_BG), "inget giltigt bankgironummer"),
    ],
  )
  def test_refuses_values_that_do_not_fit_the_record(self, instruction: MandateInstruction, message: str) -> None:
    with pytest.raises(AutogiroFormatError, match=message):
      mandate(instruction)

  def test_refuses_a_payee_that_does_not_fit_and_an_empty_section(self) -> None:
    with pytest.raises(AutogiroFormatError, match="Betalningsmottagarens bankgironummer är inget giltigt bankgironummer"):
      mandate(CancelMandate("1"), payee=AutogiroPayee(CUSTOMER_NUMBER, BAD_BG))
    with pytest.raises(AutogiroFormatError, match="Kundnummer får vara högst 6 siffror"):
      mandate(CancelMandate("1"), payee=AutogiroPayee("1234567", PAYEE_BG_DIGITS))
    with pytest.raises(AutogiroFormatError, match="inga medgivanden"):
      mandate()


class TestDebitSection:
  def test_writes_one_tk82_per_debit(self) -> None:
    line = debit(payer_number="1001", amount=1500.5, reference="1001234")
    assert len(line) == 80
    assert field(line, 1, 2) == "82"
    assert field(line, 3, 10) == "20261030"
    assert field(line, 11, 11) == "0"
    assert field(line, 12, 15) == "    "
    assert field(line, 16, 31) == "1001".zfill(16)
    assert field(line, 32, 43) == "000000150050"
    assert field(line, 44, 53) == PAYEE_BG_DIGITS.zfill(10)
    assert field(line, 54, 69) == "1001234         "
    assert field(line, 70, 80) == " " * 11

  @pytest.mark.parametrize(
    ("amount", "expected"),
    [(0.1 + 0.2, "30"), (1234.56, "123456"), (10.075, "1008"), (9_999_999_999.99, "999999999999"), (Decimal("1234.56"), "123456")],
  )
  def test_turns_kronor_into_exact_ore_also_for_sums_that_drift_in_floating_point(self, amount: float | Decimal, expected: str) -> None:
    assert field(debit(amount=amount), 32, 43) == expected.zfill(12)

  @pytest.mark.parametrize(
    ("overrides", "message"),
    [
      ({"amount": 0}, "Belopp måste vara större än noll"),
      ({"amount": -5}, "Belopp måste vara större än noll"),
      ({"date": "2026-10-16"}, "Betalningsdagen har redan passerat"),
      ({"date": "2026-02-30"}, "Betalningsdag är inget giltigt datum"),
      ({"reference": "1" * 17}, "Referens får vara högst 16 tecken"),
      ({"reference": "faktura €12"}, "Referens innehåller ett tecken som Bankgirot inte tar emot"),
    ],
  )
  def test_refuses_what_bankgirot_does_not_take(self, overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(AutogiroFormatError, match=message):
      debit(**overrides)

  def test_refuses_an_empty_section(self) -> None:
    with pytest.raises(AutogiroFormatError, match="inga betalningar"):
      debit_section(PAYEE, WRITTEN, [])


# Bankgirot's published HMAC test seal key (Bg Autogiro Teknisk manual, november 2021, 4.1).
TEST_KEY = "1234567890ABCDEF1234567890ABCDEF"
# The records sealed below and the expected KVV and MAC were computed outside the ported code.
OPENING = "0120261017AUTOGIRO" + " " * 44 + "012345" + "0009912346" + "  "
DEBIT = "8220261030" + "0" + "   " + " " + "0000000000001001" + "000000150050" + "0009912346" + "Åsa Öberg ü€x   " + " " * 11
UNSEALED = f"{OPENING}\r\n{DEBIT}\r\n"
EXPECTED_KVV = "FF365893D899291C3BF505FB3175E880"
EXPECTED_MAC = "EA3D07CC9D666395DFB4A9999F6BCD09"


class TestAutogiroFile:
  def test_ends_every_record_with_crlf_and_encodes_in_iso_8859_1(self) -> None:
    content = autogiro_file([mandate(CancelMandate("1")), debit_section(PAYEE, WRITTEN, [AutogiroDebit("2026-10-30", "2", 99, "Åsa")])])
    assert len(content.split("\r\n")) == 5
    assert content.endswith("\r\n")
    data = encode_autogiro_file(content)
    assert len(data) == 4 * 82
    # Å in the reference at position 54 of the fourth record.
    assert data[82 * 3 + 53] == 0xC5

  def test_makes_a_file_the_seal_accepts_after_sealing(self) -> None:
    content = autogiro_file([debit_section(PAYEE, WRITTEN, [AutogiroDebit("2026-10-30", "2", 99, "42")])])
    assert verify_autogiro_seal(seal_autogiro_file(content, TEST_KEY, WRITTEN), TEST_KEY) == "ok"


class TestSeal:
  def test_key_verification_value_is_the_mac_of_00000000_under_the_key(self) -> None:
    assert key_verification_value(TEST_KEY) == EXPECTED_KVV
    assert key_verification_value(TEST_KEY.lower()) == EXPECTED_KVV

  def test_takes_32_hexadecimal_digits_spaces_allowed_and_returns_them_upper_case(self) -> None:
    assert parse_seal_key("12345678 90abcdef 12345678 90abcdef") == TEST_KEY

  @pytest.mark.parametrize("key", [TEST_KEY[1:], f"{TEST_KEY[1:]}G"])
  def test_refuses_a_key_of_the_wrong_length_or_with_other_characters(self, key: str) -> None:
    with pytest.raises(AutogiroFormatError, match="32 hexadecimala tecken"):
      parse_seal_key(key)

  def test_maps_swedish_letters_to_their_7_bit_positions_and_every_other_character_to_c3(self) -> None:
    assert normalise_for_seal("Åsa Öberg ü€x").hex() == "5d7361205c62657267207ec378"
    assert normalise_for_seal("ÉÄÖÅÜéäöåü").hex() == "405b5c5d5e607b7c7d7e"
    assert normalise_for_seal("\t").hex() == "c3"

  def test_puts_the_opening_record_first_and_the_protection_record_with_kvv_and_mac_last(self) -> None:
    lines = seal_autogiro_file(UNSEALED, TEST_KEY, WRITTEN).split("\r\n")
    assert lines == ["00261017HMAC" + " " * 68, OPENING, DEBIT, f"99261017{EXPECTED_KVV}{EXPECTED_MAC}{' ' * 8}", ""]
    assert {len(line) for line in lines[:4]} == {80}

  def test_refuses_a_seal_date_that_is_not_a_date(self) -> None:
    with pytest.raises(AutogiroFormatError, match="Sigilldatum"):
      seal_autogiro_file(UNSEALED, TEST_KEY, "20261017")

  def test_accepts_the_file_it_sealed_with_lf_line_ends_too(self) -> None:
    sealed = seal_autogiro_file(UNSEALED, TEST_KEY, WRITTEN)
    assert verify_autogiro_seal(sealed, TEST_KEY) == "ok"
    assert verify_autogiro_seal(sealed.replace("\r\n", "\n"), TEST_KEY) == "ok"

  def test_says_tampered_when_one_digit_of_an_amount_changes_after_sealing(self) -> None:
    sealed = seal_autogiro_file(UNSEALED, TEST_KEY, WRITTEN)
    assert verify_autogiro_seal(sealed.replace("000000150050", "000000950050"), TEST_KEY) == "tampered"

  def test_says_wrong_key_for_a_file_sealed_with_another_key(self) -> None:
    assert verify_autogiro_seal(seal_autogiro_file(UNSEALED, TEST_KEY, WRITTEN), "FEDCBA0987654321FEDCBA0987654321") == "wrong_key"

  def test_says_not_sealed_for_a_file_without_tk00_and_tk99(self) -> None:
    assert verify_autogiro_seal(UNSEALED, TEST_KEY) == "not_sealed"


@pytest.mark.parametrize(
  ("data", "expected"),
  [
    ("Åsa".encode(), "Åsa"),
    ("Åsa".encode("latin-1"), "Åsa"),
    (b"\xef\xbb\xbf" + "Åsa".encode(), "Åsa"),
    (b"\xef\xbb\xbf" + "Åsa".encode("latin-1"), "Åsa"),
    ("Åsa".encode("utf-16"), "Åsa"),
    (b"\xfe\xff" + "Åsa".encode("utf-16-be"), "Åsa"),
    (b"\xe5\x81", "å\x81"),
  ],
)
def test_decode_file_content_reads_the_encodings_a_bank_file_comes_in(data: bytes, expected: str) -> None:
  """Added in the port: decodeFileContent's own tests are import_export's."""
  assert re.sub("\ufeff", "", decode_file_content(data)) == expected
