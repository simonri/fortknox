"""Port of src/lib/payments/__tests__/creditor-account.test.ts (14 its): the one encoder for a Swedish domestic bank-account
payee in a pain.001 file (crm#1218, crm#1219). Every account number here is invented."""

import re

import pytest
from api.cash_accounts.swedbank import swedbank_creditor_account
from api.salary.payment.bank_account import PayeeAccountError
from api.transactions.payments.creditor_account import CreditorAccountForm, creditor_account_form, domestic_creditor_account

NAME = "Sara Svensson"
SWEDBANK_IDS = {"signer_id": "123456789ORI0001", "corporate_pay_id": "123456789CPO0001"}
FORMS: tuple[CreditorAccountForm, ...] = ("split", "full_bban", "swedbank_iso2")


def full(clearing: str, account: str) -> dict[str, str]:
  return domestic_creditor_account(NAME, clearing, account, "full_bban")


class TestCreditorAccountForm:
  @pytest.mark.parametrize("bic", ["DABASESX", "dabasesx", " DABASESX ", "DABASESXXXX", "NDEASESS", "ndeasessxxx"])
  def test_reads_the_clearing_inside_the_bban(self, bic: str) -> None:
    assert creditor_account_form(bic, None) == "full_bban"

  @pytest.mark.parametrize("bic", ["ESSESESS", "HANDSESS", "SWEDSESS", "SVEASESS", "ELLFSESS", ""])
  def test_keeps_the_split_form(self, bic: str) -> None:
    assert creditor_account_form(bic, None) == "split"

  def test_takes_swedbank_mig_2_whenever_the_swedbank_ids_are_present(self) -> None:
    assert creditor_account_form("SWEDSESS", SWEDBANK_IDS) == "swedbank_iso2"


class TestFullBban:
  def test_writes_a_danske_bank_account_as_clearing_and_account_11_digits(self) -> None:
    assert full("1344", "2045678") == {"member_id": "1344", "account_id": "13442045678"}

  def test_reads_an_account_typed_with_its_clearing_in_front_the_same_way(self) -> None:
    assert full("1344", "13442045678") == {"member_id": "1344", "account_id": "13442045678"}
    assert full("1344", "1344-204 567 8")["account_id"] == "13442045678"

  def test_writes_a_handelsbanken_account_as_clearing_and_9_digits(self) -> None:
    assert full("6000", "123456789") == {"member_id": "6000", "account_id": "6000123456789"}

  def test_writes_a_nordea_personkonto_as_3300_and_the_10_digit_number(self) -> None:
    assert full("3300", "8001011234") == {"member_id": "3300", "account_id": "33008001011234"}

  def test_writes_a_swedbank_5_digit_clearing_as_the_15_digits_swedbank_states(self) -> None:
    assert full("83279", "1234567890") == {"member_id": "8327", "account_id": "832791234567890"}
    assert full("8327-9", "12345678")["account_id"] == "832790012345678"

  def test_derives_the_fifth_digit_of_an_8xxx_clearing_stored_with_four(self) -> None:
    account_id = full("8327", "1234567890")["account_id"]
    assert account_id == swedbank_creditor_account(NAME, "8327", "1234567890")["account_id"]
    assert account_id == "832791234567890"

  @pytest.mark.parametrize(
    ("clearing", "account"),
    [("1344", "2045678"), ("5037", "1234567"), ("6000", "123456789"), ("3300", "8001011234"), ("7001", "1234567"), ("83279", "1234567890")],
  )
  def test_stays_within_nordeas_11_to_15_digits(self, clearing: str, account: str) -> None:
    assert re.fullmatch(r"\d{11,15}", full(clearing, account)["account_id"])


class TestTheOtherFormsAreUnchanged:
  def test_split_keeps_the_clearing_in_cdtragt_and_the_account_alone_in_cdtracct(self) -> None:
    assert domestic_creditor_account(NAME, "1344", "2045678", "split") == {"member_id": "1344", "account_id": "2045678"}
    assert domestic_creditor_account(NAME, "83279", "1234567890", "split") == {"member_id": "8327", "account_id": "91234567890"}

  @pytest.mark.parametrize(("clearing", "account"), [("83279", "1234567890"), ("8327", "12345678"), ("1344", "2045678")])
  def test_swedbank_iso2_is_exactly_the_swedbank_mig_2_routing(self, clearing: str, account: str) -> None:
    assert domestic_creditor_account(NAME, clearing, account, "swedbank_iso2") == swedbank_creditor_account(NAME, clearing, account)


class TestRefusesWhatNoFileCanCarry:
  @pytest.mark.parametrize("form", FORMS)
  def test_an_iban_without_a_clearing_number_is_refused_by_name(self, form: CreditorAccountForm) -> None:
    with pytest.raises(PayeeAccountError) as refused:
      domestic_creditor_account(NAME, "", "SE4550000000058398257466", form)
    assert refused.value.problem == "clearing_format"
    assert NAME in str(refused.value)
    assert not re.search(r"\d{4,}", str(refused.value))

  @pytest.mark.parametrize("form", FORMS)
  def test_an_iban_typed_into_the_account_field_is_refused(self, form: CreditorAccountForm) -> None:
    with pytest.raises(PayeeAccountError):
      domestic_creditor_account(NAME, "5000", "SE4550000000058398257466", form)
