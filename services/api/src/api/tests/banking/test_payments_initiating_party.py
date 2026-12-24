"""Port of src/lib/payments/__tests__/initiating-party.test.ts (11 its): the ids each debtor bank assigns
(api.transactions.payments.initiating_party) and Nordea's file service (api.cash_accounts.nordea)."""

from typing import Any

import pytest
from api.cash_accounts.nordea import NORDEA_AGREEMENT_ID_PATTERN, NORDEA_SIGNER_ID_PATTERN, is_nordea_bic, is_nordea_company, resolve_nordea_file_ids
from api.common.zod import compile_js_regex
from api.transactions.payments.initiating_party import debtor_party_id, initiating_party_id, resolve_bank_file_ids

SWEDBANK = {"swedbank_signer_id": "123456789ORI0001", "swedbank_corporate_pay_id": "123456789CPO0001"}
SWEDBANK_IDS = {"signer_id": "123456789ORI0001", "corporate_pay_id": "123456789CPO0001"}
NORDEA = {"nordea_signer_id": "NB10000123456", "nordea_agreement_id": "NB123456"}
SIGNER_ONLY = {"nordea_signer_id": "NB10000123456"}


class TestNordeaByBicAndByCompanySettings:
  def test_reads_the_bank_part_of_the_bic(self) -> None:
    assert is_nordea_bic("NDEASESS")
    assert is_nordea_bic(" ndeasessxxx ")
    assert not is_nordea_bic("ESSESESS")
    assert not is_nordea_bic(None)

  def test_follows_the_payment_files_chain_saved_bic_else_clearing_else_bank_name(self) -> None:
    assert is_nordea_company({"bic": "NDEASESS"})
    assert is_nordea_company({"clearing_number": "3300"})
    assert is_nordea_company({"bank_name": "Nordea Bank Abp"})
    assert not is_nordea_company({"bic": "ESSESESS", "bank_name": "Nordea"})
    assert not is_nordea_company({})

  def test_takes_letters_and_digits_up_to_max35text(self) -> None:
    pattern = compile_js_regex(NORDEA_SIGNER_ID_PATTERN)
    assert pattern.search("NB10000123456")
    assert pattern.search("1234567890123")
    assert not pattern.search("NB-1000")
    assert not pattern.search("A" * 36)


class TestResolveNordeaFileIds:
  def test_asks_nothing_of_another_bank(self) -> None:
    assert resolve_nordea_file_ids("ESSESESS", None) == {"ok": True, "ids": None}
    assert resolve_nordea_file_ids("SWEDSESS", NORDEA) == {"ok": True, "ids": None}

  def test_needs_both_stored_ids_at_nordea_naming_the_signer_id_first(self) -> None:
    assert resolve_nordea_file_ids("NDEASESS", NORDEA) == {"ok": True, "ids": {"signer_id": "NB10000123456", "agreement_id": "NB123456"}}
    # crm#1530: the Signer ID alone got the file past the upload, then Nordea rejected it for the missing CCM agreement id.
    assert resolve_nordea_file_ids("NDEASESS", SIGNER_ONLY) == {"ok": False, "missing": "nordea_agreement_id"}
    assert resolve_nordea_file_ids("NDEASESS", {**NORDEA, "nordea_signer_id": "  "}) == {"ok": False, "missing": "nordea_signer_id"}
    assert resolve_nordea_file_ids("NDEASESS", None) == {"ok": False, "missing": "nordea_signer_id"}

  def test_takes_letters_and_digits_as_an_agreement_id_normalised_beforehand(self) -> None:
    pattern = compile_js_regex(NORDEA_AGREEMENT_ID_PATTERN)
    assert pattern.search("NB123456")
    assert pattern.search("1234567890")
    assert not pattern.search("NB 123456")
    assert not pattern.search("A" * 36)


class TestResolveBankFileIds:
  def test_requires_nothing_at_a_bank_that_keys_the_agreement_on_the_org_number(self) -> None:
    assert resolve_bank_file_ids("HANDSESS", {**SWEDBANK, **NORDEA}) == {
      "ok": True,
      "ids": {"swedbank": None, "nordea_signer_id": None, "nordea_agreement_id": None},
    }

  def test_names_the_empty_swedbank_columns(self) -> None:
    assert resolve_bank_file_ids("SWEDSESS", {"swedbank_signer_id": "123456789ORI0001"}) == {
      "ok": False,
      "missing": "swedbank_ids",
      "fields": ["swedbank_corporate_pay_id"],
    }
    assert resolve_bank_file_ids("SWEDSESS", SWEDBANK) == {
      "ok": True,
      "ids": {"swedbank": SWEDBANK_IDS, "nordea_signer_id": None, "nordea_agreement_id": None},
    }

  def test_refuses_a_nordea_debtor_without_both_its_ids_naming_the_empty_columns(self) -> None:
    assert resolve_bank_file_ids("NDEASESS", SWEDBANK) == {
      "ok": False,
      "missing": "nordea_signer_id",
      "fields": ["nordea_signer_id", "nordea_agreement_id"],
    }
    assert resolve_bank_file_ids("NDEASESS", SIGNER_ONLY) == {"ok": False, "missing": "nordea_agreement_id", "fields": ["nordea_agreement_id"]}
    assert resolve_bank_file_ids("NDEASESS", NORDEA) == {"ok": True, "ids": {"swedbank": None, **NORDEA}}


class TestPartyIds:
  @pytest.mark.parametrize(
    ("debtor", "expected"),
    [
      ({"org_number": "556677-8899", "swedbank": SWEDBANK_IDS}, {"id": "123456789ORI0001", "scheme": "BANK"}),
      ({"org_number": "556677-8899", **SIGNER_ONLY}, {"id": "NB10000123456", "scheme": "CUST"}),
      ({"org_number": "556677-8899", "swedbank": None, "nordea_signer_id": None}, {"id": "5566778899", "scheme": None}),
      ({"org_number": ""}, None),
    ],
  )
  def test_the_initiating_party_is_the_bank_assigned_id_else_the_org_number_digits(self, debtor: dict[str, Any], expected: dict[str, Any] | None) -> None:
    assert initiating_party_id(debtor) == expected

  @pytest.mark.parametrize(
    ("debtor", "expected"),
    [
      ({"org_number": "556677-8899", "swedbank": SWEDBANK_IDS}, {"id": "123456789CPO0001", "scheme": "BANK"}),
      ({"org_number": "556677-8899", **NORDEA}, {"id": "NB123456", "scheme": "BANK"}),
      # A Nordea batch made before the agreement id was stored keeps the org number.
      ({"org_number": "556677-8899", **SIGNER_ONLY}, {"id": "5566778899", "scheme": None}),
      ({"org_number": ""}, None),
    ],
  )
  def test_the_debtor_is_the_banks_agreement_id_else_the_org_number_digits(self, debtor: dict[str, Any], expected: dict[str, Any] | None) -> None:
    assert debtor_party_id(debtor) == expected
