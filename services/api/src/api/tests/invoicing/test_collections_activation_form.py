"""src/lib/collections/__tests__/activation-form.test.ts, activation-defaults.test.ts and amount-text.test.ts (invoicing.api.15).
The schemas and validators over a seeded grid against Node: tests/parity/invoicing/test_parity_collections_adapters.py."""

import re
from typing import Any

import pytest
from api.common.zod import ZodModel, safe_parse, zod_output
from api.invoices import collections
from api.invoices import collections_activation_form as form
from api.invoices.collections_amount_text import format_invoice_amount, format_kronor

COMPANY: dict[str, Any] = {
  "name": "Test AB",
  "addressLine1": "Storgatan 1",
  "addressLine2": None,
  "postalCode": "111 22",
  "city": "Stockholm",
  "email": "a@b.se",
  "phone": None,
  "vatRegistered": False,
  "vatNumber": None,
  "payout": {"cashAccountId": "33333333-3333-4333-8333-333333333333", "kind": "bankgiro"},
}
KYC: dict[str, Any] = {
  "businessDescription": "Bygg",
  "invoicesAbroad": False,
  "invoicesAbroadDescription": None,
  "pep": False,
  "pepDescription": None,
  "sanctions": False,
  "sanctionsDescription": None,
}
RULES: dict[str, Any] = {
  "minimumAmount": 100,
  "defaultStartStep": "reminder",
  "reminderFeeTermsSince": None,
  "lateInterest": None,
  "ladderMode": None,
}
ACCOUNT: dict[str, Any] = {
  "id": "acc",
  "name": "Företagskonto",
  "ledger_account": "1930",
  "enabled": True,
  "bankgiro": "5050-1055",
  "plusgiro": "4 77 22-4",
  "clearing_number": "8327-9",
  "account_number": "914 123 456-7",
}


def issues(schema: type[ZodModel], body: Any) -> list[tuple[str, str]]:
  result = safe_parse(schema, body)
  return [] if result.error is None else [(".".join(str(p) for p in i.path), i.message) for i in result.error.issues]


class TestPayoutChoices:
  def test_offers_bankgiro_plusgiro_and_bank_account_per_enabled_bank_account_digits_only(self) -> None:
    assert [(o.kind, o.number, o.ledger_account) for o in form.payout_options([ACCOUNT])] == [
      ("bankgiro", "50501055", "1930"),
      ("plusgiro", "477224", "1930"),
      ("bank_account", "83279-9141234567", "1930"),
    ]

  @pytest.mark.parametrize("change", [{"enabled": False}, {"ledger_account": "1910"}, {"ledger_account": "1686"}])
  def test_never_pays_out_to_a_disabled_account_a_till_or_a_payment_providers_clearing_account(self, change: dict[str, Any]) -> None:
    assert form.payout_options([ACCOUNT | change]) == []

  def test_leaves_out_numbers_that_cannot_be_sent(self) -> None:
    assert form.payout_options([ACCOUNT | {"bankgiro": "123", "plusgiro": "4-2", "clearing_number": None}]) == []

  def test_finds_the_chosen_option_by_account_and_kind(self) -> None:
    options = form.payout_options([ACCOUNT])
    found = form.find_payout_option(options, cash_account_id="acc", kind="plusgiro")
    assert found is not None and found.number == "477224"
    assert form.find_payout_option(options, cash_account_id="other", kind="plusgiro") is None


class TestRules:
  @pytest.mark.parametrize(("amount", "ok"), [(0, True), (100.5, True), (100.55, True), (100.555, False), (-1, False), (float("nan"), False)])
  def test_reads_amounts_as_kronor_with_at_most_two_decimals(self, amount: float, ok: bool) -> None:
    assert form.is_amount(amount) is ok

  def test_takes_dates_that_are_real_and_not_after_today(self) -> None:
    assert form.past_date_error("2026-10-04", "2026-10-04") is None
    assert form.past_date_error("2026-10-05", "2026-10-04") == "date_in_future"
    assert form.past_date_error("2026-02-30", "2026-10-04") == "invalid_date"

  def test_requires_the_reminder_choice_only_where_it_is_offered_and_a_whole_interest_agreement(self) -> None:
    assert form.validate_rules_step(RULES, today="2026-10-04", require_ladder_choice=True) == {"ladderMode": "required"}
    assert form.validate_rules_step(RULES, today="2026-10-04", require_ladder_choice=False) == {}
    broken = RULES | {"lateInterest": {"percent": 101, "agreedSince": ""}}
    assert form.validate_rules_step(broken, today="2026-10-04", require_ladder_choice=False) == {
      "lateInterestPercent": "invalid_percent",
      "lateInterestAgreedSince": "invalid_date",
    }


class TestCompanyAndKnowYourCustomerSteps:
  def test_checks_the_fields_a_provider_needs(self) -> None:
    assert form.validate_company_step(COMPANY) == {}
    assert form.is_swedish_postal_code("11122")
    assert not form.is_swedish_postal_code("1112")
    assert form.is_swedish_vat_number("SE 5560 1257 9001")
    assert not form.is_swedish_vat_number("556012579001")
    broken = COMPANY | {"name": " ", "vatRegistered": True, "vatNumber": None, "payout": None}
    assert form.validate_company_step(broken) == {"name": "required", "vatNumber": "required", "payout": "required"}

  def test_asks_for_a_description_whenever_a_question_is_answered_yes(self) -> None:
    kyc = KYC | {"invoicesAbroad": True, "pep": True, "pepDescription": " "}
    assert form.validate_kyc_step(kyc) == {"invoicesAbroadDescription": "required", "pepDescription": "required"}

  def test_never_takes_an_unanswered_yes_no_question_as_a_no(self) -> None:
    kyc = KYC | {"pep": None, "sanctions": None}
    assert form.validate_kyc_step(kyc) == {"pep": "answer_required", "sanctions": "answer_required"}
    assert issues(form.KycStepSchema, kyc) == [("pep", "answer_required"), ("sanctions", "answer_required")]


class TestRequestSchemas:
  rules = RULES | {"minimumAmount": 1, "ladderMode": "off"}

  def test_words_a_refused_field_with_its_error_key(self) -> None:
    body = {"company": COMPANY, "kyc": KYC | {"businessDescription": "x"}, "rules": self.rules}
    assert issues(collections.onboarding_body_schema(), body) == [("kyc.businessDescription", "required")]

  def test_no_longer_takes_the_owners_personnummer(self) -> None:
    body = {"company": COMPANY | {"ownerPersonalNumber": "195001182046"}, "kyc": KYC, "rules": self.rules}
    result = safe_parse(form.OnboardingBodySchema, body)
    assert result.success
    assert zod_output(result.data)["company"] == COMPANY

  def test_needs_a_signer_e_mail_only_when_the_provider_mails_the_link(self) -> None:
    schema = collections.signature_body_schema()
    assert issues(schema, {"sendToSigner": False, "signerEmail": None}) == []
    assert issues(schema, {"sendToSigner": True, "signerEmail": None}) == [("signerEmail", "required")]
    result = safe_parse(schema, {"sendToSigner": True, "signerEmail": "vd@test.se"})
    assert result.data is not None and result.data.language == "sv"

  def test_refuses_an_empty_settings_change(self) -> None:
    schema = collections.settings_patch_schema()
    assert issues(schema, {}) == [("", "required")]
    assert issues(schema, {"distributionEnabled": False}) == []


class TestOneScreenActivation:
  """activation-defaults.test.ts."""

  def test_starts_with_a_reminder_100_kr_no_fee_date_or_agreed_interest_and_the_morning_proposals_on(self) -> None:
    assert form.default_activation_rules(True) == RULES | {"ladderMode": "staged"}
    assert form.DEFAULT_MINIMUM_AMOUNT == 100

  def test_leaves_the_proposals_off_where_the_installation_does_not_offer_them(self) -> None:
    assert form.default_activation_rules(False)["ladderMode"] == "off"

  @pytest.mark.parametrize("offered", [True, False])
  def test_passes_the_same_rule_validation_the_route_runs(self, offered: bool) -> None:
    assert form.validate_rules_step(form.default_activation_rules(offered), today="2026-10-09", require_ladder_choice=offered) == {}

  def test_sends_the_consent_before_the_application_when_there_is_no_connection_yet(self) -> None:
    assert form.activation_requests(False) == ["consent", "onboarding"]

  def test_sends_only_the_application_once_the_consent_is_recorded(self) -> None:
    assert form.activation_requests(True) == ["onboarding"]

  @staticmethod
  def _can_submit(**changes: Any) -> bool:
    return form.activation_can_submit(**({"connected": False, "accept_terms": True, "accept_data_sharing": True, "payout_options": 1} | changes))

  def test_needs_both_consents_before_the_connection_exists(self) -> None:
    assert self._can_submit()
    assert not self._can_submit(accept_terms=False)
    assert not self._can_submit(accept_data_sharing=False)

  def test_does_not_ask_again_once_consented(self) -> None:
    assert self._can_submit(connected=True, accept_terms=False, accept_data_sharing=False)

  def test_needs_somewhere_for_payouts_to_land(self) -> None:
    assert not self._can_submit(payout_options=0)
    assert not self._can_submit(connected=True, payout_options=0)

  @pytest.mark.parametrize(("answer", "shown"), [(True, True), (False, False), (None, False)])
  def test_shows_the_beskriv_box_of_a_question_only_after_the_answer_ja(self, answer: bool | None, shown: bool) -> None:
    assert form.kyc_description_shown(answer) is shown

  def test_writes_a_giro_number_with_its_hyphen_like_the_rest_of_the_app(self) -> None:
    assert form.payout_number_text("bankgiro", "55551238") == "5555-1238"
    assert form.payout_number_text("bankgiro", "1234566") == "123-4566"
    assert form.payout_number_text("plusgiro", "45674") == "4567-4"
    assert form.payout_number_text("bank_account", "8327-123456789") == "8327-123456789"


def plain(text: str) -> str:
  """Intl separates groups and the unit with no-break spaces; compare with plain ones."""
  return re.sub(r"\s", " ", text)


class TestAmountText:
  """amount-text.test.ts."""

  @pytest.mark.parametrize(("amount", "text"), [(12500, "12 500 kr"), (0, "0 kr"), (10625.004, "10 625 kr")])
  def test_shows_whole_kronor_without_decimals(self, amount: float, text: str) -> None:
    assert plain(format_kronor(amount)) == text

  @pytest.mark.parametrize(("amount", "text"), [(11250.5, "11 250,50 kr"), (62.5, "62,50 kr"), (0.1 + 0.2, "0,30 kr")])
  def test_shows_ore_always_both_digits_only_when_the_amount_is_not_whole_kronor(self, amount: float, text: str) -> None:
    assert plain(format_kronor(amount)) == text

  def test_keeps_the_sign(self) -> None:
    assert re.fullmatch("[-\u2212]62,50 kr", plain(format_kronor(-62.5)))
    assert re.fullmatch("[-\u2212]1 500 kr", plain(format_kronor(-1500)))

  @pytest.mark.parametrize("amount", [12500, 0, 10625.004, 11250.5, 62.5, 0.1 + 0.2, -62.5, -1500, 1.005])
  def test_an_invoice_amount_reads_exactly_as_format_kronor_for_sek_and_for_a_missing_currency(self, amount: float) -> None:
    assert format_invoice_amount(amount, "SEK") == format_kronor(amount)
    assert format_invoice_amount(amount, None) == format_kronor(amount)

  @pytest.mark.parametrize(
    ("amount", "currency", "text"),
    [(1234.5, "USD", "1 234,50 US$"), (12500, "USD", "12 500 US$"), (1000, "EUR", "1 000 €"), (10625.004, "USD", "10 625 US$")],
  )
  def test_labels_a_foreign_invoice_with_its_own_currency_never_kr(self, amount: float, currency: str, text: str) -> None:
    assert plain(format_invoice_amount(amount, currency)) == text
