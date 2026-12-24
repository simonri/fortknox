"""Port of src/lib/bank-feed/__tests__/failure-text.test.ts (11): what a failed BankID consent means to the person
(api.transactions.bank_feed_failure_text)."""

import json
from pathlib import Path
from typing import Any

import pytest
from api.transactions.bank_feed_failure_text import (
  OPEN_BANKING_FAILURE_TEXTS,
  OPEN_BANKING_GENERIC_FAILURE,
  OPEN_BANKING_PERMANENT_FAILURES,
  bank_refusal_message,
  consent_failure_text,
  is_permanent_consent_failure,
  refusal_names_reason,
)

MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages"


def bank_feed_messages(lang: str) -> dict[str, Any]:
  return json.loads((MESSAGES / f"{lang}.json").read_text())["bankFeed"]


class TestConsentFailureText:
  def test_answers_the_provider_code_in_both_languages_case_insensitively_and_the_generic_sentence_otherwise(self) -> None:
    assert consent_failure_text("AUTHENTICATION_SESSION_PSU_CANCELLED").sv == "Användaren avbröt autentiseringen."
    assert consent_failure_text(" signing_session_expired ") == OPEN_BANKING_FAILURE_TEXTS["SIGNING_SESSION_EXPIRED"]
    assert consent_failure_text("SOMETHING_NEW") == OPEN_BANKING_GENERIC_FAILURE
    assert consent_failure_text(None) == OPEN_BANKING_GENERIC_FAILURE

  def test_is_published_word_for_word_under_the_bank_feed_namespace_of_both_message_files(self) -> None:
    for lang in ("sv", "en"):
      published = bank_feed_messages(lang)
      assert published["failure"] == {code: getattr(t, lang) for code, t in OPEN_BANKING_FAILURE_TEXTS.items()}
      assert published["failure_generic"] == getattr(OPEN_BANKING_GENERIC_FAILURE, lang)

  def test_tells_the_person_to_start_again_on_the_banks_page_when_the_bank_imposed_it(self) -> None:
    redirect = consent_failure_text("SCA_REDIRECT_UNSUPPORTED")
    assert redirect.sv == "Banken vill att du signerar på sin egen sida. Starta om och välj att signera på bankens sida."
    assert "stöds inte" not in redirect.sv
    assert "not supported" not in redirect.en

  def test_has_a_text_for_every_code_a_flow_can_hit_and_marks_the_ones_resolved_in_the_online_bank_as_permanent(self) -> None:
    for code in (
      "PSU_CREDENTIALS_INVALID",
      "PSU_OPEN_BANKING_RIGHTS_MISSING",
      "BANK_AGREEMENT_MISSING",
      "BANKID_EXTENDED_USE_REQUIRED",
      "KYC_INVALID",
      "AUTHENTICATION_SESSION_ONGOING",
      "STRONGER_AUTHENTICATION_NEEDED",
      "BANK_REQUEST_LIMIT_EXCEEDED",
    ):
      assert code in OPEN_BANKING_FAILURE_TEXTS
      assert consent_failure_text(code) != OPEN_BANKING_GENERIC_FAILURE
    for code in (
      "BANK_AGREEMENT_MISSING",
      "BANKID_EXTENDED_USE_REQUIRED",
      "BANKID_NOT_ACTIVATED",
      "KYC_INVALID",
      "PSU_OPEN_BANKING_RIGHTS_MISSING",
      "PSU_RIGHTS_MISSING",
      "PSU_CREDENTIALS_INVALID",
      "PSU_ACCOUNT_MISSING",
    ):
      assert is_permanent_consent_failure(code) is True, code
      assert code in OPEN_BANKING_FAILURE_TEXTS
    assert is_permanent_consent_failure(" kyc_invalid ") is True
    # Trying again helps here: a session that ran out, a cancelled signing, a busy bank, an unknown code.
    for retryable in (
      "SIGNING_SESSION_EXPIRED",
      "AUTHENTICATION_SESSION_PSU_CANCELLED",
      "BANK_REQUEST_LIMIT_EXCEEDED",
      "AUTHENTICATION_SESSION_ONGOING",
      "SCA_REDIRECT_UNSUPPORTED",
      "SOMETHING_NEW",
      None,
      "",
    ):
      assert is_permanent_consent_failure(retryable) is False, retryable
    assert OPEN_BANKING_PERMANENT_FAILURES <= OPEN_BANKING_FAILURE_TEXTS.keys()

  def test_uses_no_em_or_en_dashes(self) -> None:
    for t in OPEN_BANKING_FAILURE_TEXTS.values():
      assert not {"\u2013", "\u2014"} & set(t.sv + t.en)


class TestRefusalNamesReason:
  @pytest.mark.parametrize(
    "code", ["AUTHENTICATION_SESSION_ONGOING", "KYC_INVALID", "PSU_AUTHORISER_ID_MISSING", "AFFILIATED_ASPSP_ID_MISSING", " psu_rights_missing "]
  )
  def test_is_true_for_a_code_with_a_sentence_of_its_own_whatever_its_case(self, code: str) -> None:
    assert refusal_names_reason(code) is True

  @pytest.mark.parametrize("code", ["FORMAT_ERROR", "CONNECTOR_AIS_REFUSED", "UNEXPECTED_ERROR", " unexpected_error ", "toString", "", None])
  def test_is_false_when_the_person_would_only_get_the_generic_line(self, code: str | None) -> None:
    assert refusal_names_reason(code) is False


class TestBankRefusalMessage:
  def test_words_the_banks_code_in_the_readers_language_for_a_refusal_and_for_a_bank_that_does_not_answer(self) -> None:
    details = {"provider_code": "AUTHENTICATION_SESSION_ONGOING"}
    assert bank_refusal_message("BANK_PROVIDER_REFUSED", details, "en") == "Another login session is already in progress. Wait a few minutes and try again."
    assert bank_refusal_message("BANK_PROVIDER_REFUSED", details, "sv") == "En annan inloggningssession pågår redan. Vänta några minuter och försök igen."
    assert (
      bank_refusal_message("BANK_PROVIDER_UNAVAILABLE", {"provider_code": "BANK_SERVICE_UNAVAILABLE"}, "en")
      == OPEN_BANKING_FAILURE_TEXTS["BANK_SERVICE_UNAVAILABLE"].en
    )

  def test_has_every_sentence_of_the_table_in_both_languages_whatever_the_case_of_the_code(self) -> None:
    for code, t in OPEN_BANKING_FAILURE_TEXTS.items():
      assert bank_refusal_message("BANK_PROVIDER_REFUSED", {"provider_code": code}, "sv") == t.sv
      assert bank_refusal_message("BANK_PROVIDER_REFUSED", {"provider_code": f" {code.lower()} "}, "en") == t.en

  @pytest.mark.parametrize(
    "details",
    [
      {"provider_code": "FORMAT_ERROR"},
      {"provider_code": "constructor"},
      {"provider_code": "__proto__"},
      {"provider_code": ""},
      {"provider_code": 7},
      {},
      None,
    ],
  )
  def test_is_none_for_a_code_without_a_sentence_so_the_registry_line_stands(self, details: Any) -> None:
    assert bank_refusal_message("BANK_PROVIDER_REFUSED", details, "en") is None

  @pytest.mark.parametrize("code", ["BANK_CONSENT_OVER", "BANK_CONSENT_CHANGED", "BANK_SYNC_COOLDOWN", "PAYMENT_PROVIDER_REFUSED", None, 42])
  def test_is_none_for_every_other_error_code_also_one_whose_details_name_a_provider_code(self, code: Any) -> None:
    assert bank_refusal_message(code, {"provider_code": "CONSENT_EXPIRED"}, "en") is None
