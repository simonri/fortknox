"""src/lib/pending-operations/schemas/__tests__/company-settings.test.ts: the machine-door input of settings.update
(gnubok_update_company_settings, PATCH /api/v1/companies/:companyId/settings) and the upgrade of rows staged in the old shape."""

from typing import Any

import pytest
from api.agent.pending.schemas.company_settings import upgrade_legacy_company_settings_params
from api.common.zod import ZodValidationError, parse, safe_parse
from api.operations.company_settings import SETTINGS_UPDATE


def accept(body: dict[str, Any]) -> Any:
  return parse(SETTINGS_UPDATE.input, body)


def refusal(body: dict[str, Any]) -> str:
  error = safe_parse(SETTINGS_UPDATE.input, body).error
  assert isinstance(error, ZodValidationError)
  return "; ".join(issue.message for issue in error.issues).lower()


class TestFieldSet:
  def test_accepts_the_original_banking_and_reference_fields(self) -> None:
    parsed = accept(
      {"bank_name": "Testbanken", "clearing_number": "1234", "account_number": "1234567", "bankgiro": "5050-1055", "contact_person": "Test Contact"}
    )
    assert (parsed.bankgiro, parsed.contact_person) == ("5050-1055", "Test Contact")

  def test_accepts_the_wider_non_legal_settings_the_dashboard_writes(self) -> None:
    parsed = accept(
      {
        "company_name": "Acme AB",
        "invoice_email_cc_addresses": ["kopia@example.se"],
        "default_voucher_series": "B",
        "reminder_days_level_1": 10,
        "quotes_enabled": False,
      }
    )
    assert (parsed.invoice_email_cc_addresses, parsed.default_voucher_series) == (["kopia@example.se"], "B")

  def test_accepts_an_empty_email_and_refuses_a_malformed_one(self) -> None:
    assert accept({"email": ""}).email == ""
    assert refusal({"email": "not-an-email"})

  def test_accepts_null_invoice_email_texts(self) -> None:
    assert accept({"invoice_email_texts": None}).invoice_email_texts is None

  def test_requires_at_least_one_field(self) -> None:
    assert "at least one" in refusal({})

  @pytest.mark.parametrize(
    ("key", "value"),
    [
      ("vat_registered", True),
      ("accounting_method", "cash"),
      ("defer_invoice_booking", True),
      ("bookkeeping_locked_through", "2026-01-31"),
      ("org_number", "556677-8899"),
      ("entity_type", "aktiebolag"),
      ("default_our_reference", "Sneaky"),
      ("salary_pay_day", 25),
    ],
  )
  def test_refuses_a_field_of_another_door_or_none(self, key: str, value: Any) -> None:
    assert "unrecognized key" in refusal({"bank_name": "Testbanken", key: value})


class TestMachineDoorRules:
  def test_refuses_a_bankgiro_number_with_a_wrong_check_digit(self) -> None:
    assert "invalid bankgiro number" in refusal({"bankgiro": "991-2345"})

  def test_accepts_every_placeholder_in_the_fixed_set_case_and_space_insensitive(self) -> None:
    body = "Faktura {fakturanummer} till {kundnamn} ({förnamn}) fran {företag}, forfaller {förfallodatum}, belopp {belopp}."
    assert accept({"invoice_email_texts": {"sv": {"body": body, "subject": "Faktura { Fakturanummer }"}}})

  def test_refuses_an_unknown_placeholder_in_any_language_and_field(self) -> None:
    assert "unknown placeholder {ocr}" in refusal({"invoice_email_texts": {"sv": {"body": "Betala med OCR {ocr}."}}})
    assert "unknown placeholder {faktura_nr}" in refusal({"invoice_email_texts": {"en": {"subject": "Invoice {faktura_nr}"}}})


class TestUpgradeLegacyParams:
  def test_lifts_the_changes_to_the_flat_input_and_renames_the_reference(self) -> None:
    upgraded = upgrade_legacy_company_settings_params({"changes": {"bankgiro": "5050-1055", "default_our_reference": "Anna"}})
    assert upgraded == {"bankgiro": "5050-1055", "contact_person": "Anna"}

  def test_keeps_a_null_reference(self) -> None:
    assert upgrade_legacy_company_settings_params({"changes": {"default_our_reference": None}}) == {"contact_person": None}

  def test_passes_flat_params_and_anything_unexpected_through_untouched(self) -> None:
    assert upgrade_legacy_company_settings_params({"phone": "08-1"}) == {"phone": "08-1"}
    odd = {"changes": {"phone": "08-1"}, "company_id": "x"}
    assert upgrade_legacy_company_settings_params(odd) is odd
