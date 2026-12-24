"""Port of src/lib/payments/__tests__/swedbank.test.ts (16 its): Swedbank's file service (api.cash_accounts.swedbank)."""

import pytest
from api.cash_accounts.swedbank import (
  SWEDBANK_CORPORATE_PAY_ID_PATTERN,
  SWEDBANK_SIGNER_ID_PATTERN,
  is_swedbank_bic,
  is_swedbank_company,
  normalize_swedbank_id,
  resolve_swedbank_file_ids,
  swedbank_creditor_account,
  swedbank_iso2_pays_payee,
)
from api.common.zod import compile_js_regex
from api.salary.payment.bank_account import PayeeAccountError

IDS = {"swedbank_signer_id": "123456789ORI0001", "swedbank_corporate_pay_id": "123456789CPO0001"}


class TestIsSwedbankBic:
  @pytest.mark.parametrize("bic", ["SWEDSESS", "swedsess", " SWEDSESS ", "SWEDSESSXXX", "SWED SESS"])
  def test_reads_the_bank_part_of_the_bic(self, bic: str) -> None:
    assert is_swedbank_bic(bic)

  @pytest.mark.parametrize("bic", ["HANDSESS", "ESSESESS", "NDEASESS", "DABASESX", "SWEDSES", "", None])
  def test_is_false_for_every_other_bank_and_for_no_bic(self, bic: str | None) -> None:
    assert not is_swedbank_bic(bic)


class TestIsSwedbankCompany:
  def test_trusts_a_saved_bic_first(self) -> None:
    assert is_swedbank_company({"bic": "SWEDSESS", "clearing_number": "6000"})
    assert not is_swedbank_company({"bic": "HANDSESS", "clearing_number": "8327"})

  def test_derives_the_bank_from_the_clearing_number_when_no_bic_is_saved(self) -> None:
    assert is_swedbank_company({"bic": None, "clearing_number": "7889"})
    assert is_swedbank_company({"bic": "", "clearing_number": "8327-9"})
    assert not is_swedbank_company({"bic": None, "clearing_number": "6000"})

  def test_falls_back_to_the_bank_name(self) -> None:
    assert is_swedbank_company({"bank_name": "Swedbank"})
    assert not is_swedbank_company({"bank_name": "Handelsbanken"})
    assert not is_swedbank_company({})


class TestIdFormats:
  def test_drops_spaces_and_hyphens_and_upper_cases_what_was_typed(self) -> None:
    assert normalize_swedbank_id("123456789-ori-0001") == "123456789ORI0001"
    assert normalize_swedbank_id(" 123456789 CPO 0001 ") == "123456789CPO0001"

  def test_matches_the_mig_2_examples_and_refuses_an_org_number_or_a_swapped_id(self) -> None:
    signer, corporate_pay = compile_js_regex(SWEDBANK_SIGNER_ID_PATTERN), compile_js_regex(SWEDBANK_CORPORATE_PAY_ID_PATTERN)
    assert signer.search("123456789ORI0001")
    assert corporate_pay.search("123456789CPO0001")
    assert not signer.search("5566778899")
    assert not signer.search("123456789CPO0001")
    assert not corporate_pay.search("123456789ORI0001")


class TestResolveSwedbankFileIds:
  def test_asks_nothing_of_a_debtor_at_another_bank_stored_ids_or_not(self) -> None:
    assert resolve_swedbank_file_ids("HANDSESS", IDS) == {"ok": True, "ids": None}
    assert resolve_swedbank_file_ids("ESSESESS", None) == {"ok": True, "ids": None}

  def test_hands_a_swedbank_debtor_both_ids(self) -> None:
    assert resolve_swedbank_file_ids("SWEDSESS", IDS) == {
      "ok": True,
      "ids": {"signer_id": "123456789ORI0001", "corporate_pay_id": "123456789CPO0001"},
    }

  def test_is_not_ok_for_a_swedbank_debtor_missing_either_id(self) -> None:
    assert resolve_swedbank_file_ids("SWEDSESS", None) == {"ok": False}
    assert resolve_swedbank_file_ids("SWEDSESS", {"swedbank_signer_id": "123456789ORI0001"}) == {"ok": False}
    assert resolve_swedbank_file_ids("swedsess", {**IDS, "swedbank_corporate_pay_id": "  "}) == {"ok": False}


class TestSwedbankCreditorAccount:
  def test_keeps_the_separate_form_for_a_4_digit_clearing_that_does_not_start_with_8(self) -> None:
    assert swedbank_creditor_account("Anna", "6000", "123456789") == {"member_id": "6000", "account_id": "123456789"}
    assert swedbank_creditor_account("Sven", "7889", "3960210") == {"member_id": "7889", "account_id": "3960210"}

  def test_writes_a_5_digit_8xxxx_clearing_as_8cccc_and_a_15_digit_bban(self) -> None:
    assert swedbank_creditor_account("Karl", "8901-1", "914 616 842-3") == {"member_id": "89011", "account_id": "890119146168423"}

  def test_zero_fills_a_short_account_to_15_digits(self) -> None:
    assert swedbank_creditor_account("Karl", "89112", "4245210") == {"member_id": "89112", "account_id": "891120004245210"}

  def test_derives_the_fifth_clearing_digit_when_the_clearing_is_stored_with_four(self) -> None:
    assert swedbank_creditor_account("Karl", "8901", "9146168423") == {"member_id": "89011", "account_id": "890119146168423"}

  def test_refuses_an_account_no_file_can_carry(self) -> None:
    with pytest.raises(PayeeAccountError):
      swedbank_creditor_account("Eva", "12", "1")


def test_iso2_pays_to_a_bank_account_and_to_no_bankgiro_or_plusgiro_number() -> None:
  """crm#1156: Swedbank's ISO 2.0 service pays bank account to bank account only."""
  assert swedbank_iso2_pays_payee("bank_account")
  assert not swedbank_iso2_pays_payee("bankgiro")
  assert not swedbank_iso2_pays_payee("plusgiro")
