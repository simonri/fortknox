# ruff: noqa: E501 (expected messages are kept on one line, verbatim from the TS)
"""Port of src/lib/errors/__tests__/get-error-message.test.ts.

The typed bookkeeping errors (lib/bookkeeping/errors.ts) and the invoice payment-account helpers
(lib/invoices/payment-accounts.ts, ported early by invoicing.api.01) are other modules' ports; the cases run against
them."""

import json
import re
from typing import Any

import pytest
import structlog
from api.bookkeeping.service import TargetPeriodClosedError
from api.common import structured_errors
from api.common.error_messages import get_error_message, get_provider_resource_forbidden_message, is_swedish_user_message, looks_like_user_facing_swedish
from api.common.errors import error_response, error_response_from_code, get_structured_error
from api.common.js_error import error_with
from api.common.structured_errors import get_error_entry, list_error_codes
from api.tests.platform.errors_at_pin import at_pin, errors_at_pin, pin_value

PAYMENT_ACCOUNTS = "src/lib/cash-accounts/invoice-payment-accounts.ts"
LOG = structlog.get_logger()


def entry(code: str) -> Any:
  found = get_error_entry(code)
  assert found is not None
  return found


class TestTypedBookkeepingErrorCodes:
  def test_accounts_not_in_chart_lists_accounts_to_activate(self) -> None:
    msg = get_error_message({"error": {"code": "ACCOUNTS_NOT_IN_CHART", "message": "...", "account_numbers": ["1930", "2641"]}})
    assert msg == "Följande konton behöver aktiveras: 1930, 2641"

  def test_journal_entry_not_balanced_with_details_rich_amount_message(self) -> None:
    msg = get_error_message(
      {
        "error": {
          "code": "JOURNAL_ENTRY_NOT_BALANCED",
          "message": "Journal entry is not balanced: debits (100) != credits (80)",
          "details": {"totalDebit": 100, "totalCredit": 80, "kind": "draft"},
        }
      }
    )
    assert "balanserar inte" in msg
    assert "debet" in msg
    assert "kredit" in msg
    assert re.search("100", msg)
    assert re.search("80", msg)

  def test_journal_entry_not_balanced_without_details_fallback_swedish_message(self) -> None:
    msg = get_error_message({"error": {"code": "JOURNAL_ENTRY_NOT_BALANCED", "message": "..."}})
    assert msg == "Verifikationen balanserar inte. Kontrollera att debet och kredit är lika stora."

  @pytest.mark.parametrize(
    ("code", "expected"),
    [
      ("FISCAL_PERIOD_NOT_FOUND", "Räkenskapsperioden kunde inte hittas."),
      ("ENTRY_DATE_OUTSIDE_FISCAL_PERIOD", "Datumet ligger utanför det valda räkenskapsåret."),
      ("JOURNAL_ENTRY_NOT_FOUND", "Verifikationen kunde inte hittas."),
      ("CANNOT_REVERSE_NON_POSTED", "Endast bokförda verifikationer kan stornas."),
      ("CANNOT_CORRECT_NON_POSTED", "Endast bokförda verifikationer kan rättas."),
      ("CURRENCY_REVALUATION_ALREADY_EXISTS", "En valutaomvärdering finns redan för denna period."),
      ("INVALID_MAPPING_RESULT", "Kontering saknas för transaktionen. Kontrollera bokföringsreglerna."),
    ],
  )
  def test_code_swedish_message(self, code: str, expected: str) -> None:
    """One TS case per code (FISCAL_PERIOD_NOT_FOUND, ENTRY_DATE_OUTSIDE_FISCAL_PERIOD, JOURNAL_ENTRY_NOT_FOUND,
    CANNOT_REVERSE_NON_POSTED, CANNOT_CORRECT_NON_POSTED, CURRENCY_REVALUATION_ALREADY_EXISTS,
    INVALID_MAPPING_RESULT)."""
    assert get_error_message({"error": {"code": code, "message": "..."}}) == expected

  def test_entry_already_reversed_swedish_concurrent_conflict_message(self) -> None:
    msg = get_error_message({"error": {"code": "ENTRY_ALREADY_REVERSED", "message": "..."}})
    assert "redan stornats" in msg
    assert "Ladda om sidan" in msg

  def test_bookkeeping_database_error_generic_kunde_inte_sparas_when_no_pattern_matches(self) -> None:
    msg = get_error_message({"error": {"code": "BOOKKEEPING_DATABASE_ERROR", "message": 'Database operation "commit_entry" failed: some random constraint'}})
    assert msg == "Verifikationen kunde inte sparas. Försök igen."

  def test_bookkeeping_database_error_falls_through_to_regex_pattern_for_period_lock(self) -> None:
    msg = get_error_message({"error": {"code": "BOOKKEEPING_DATABASE_ERROR", "message": "Cannot create entry in locked/closed fiscal period"}})
    assert msg == "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."


class TestTypedBookkeepingErrorInstances:
  def test_journal_entry_not_balanced_error_instance_rich_swedish_amount_message(self) -> None:
    from api.bookkeeping.service import JournalEntryNotBalancedError

    msg = get_error_message(JournalEntryNotBalancedError(100, 80), context="transaction")
    assert "balanserar inte" in msg
    assert re.search("100", msg) and re.search("80", msg)
    assert "Journal entry is not balanced" not in msg

  def test_bookkeeping_database_error_instance_swedish_never_the_raw_constraint_string(self) -> None:
    from api.bookkeeping.service import BookkeepingDatabaseError

    msg = get_error_message(
      BookkeepingDatabaseError("commit_entry", 'new row for relation "journal_entries" violates check constraint "check_balanced"'), context="transaction"
    )
    assert msg == "Verifikationen kunde inte sparas. Försök igen."
    assert "check constraint" not in msg
    assert "Database operation" not in msg

  def test_bookkeeping_database_error_instance_wrapping_a_period_lock_trigger(self) -> None:
    from api.bookkeeping.service import BookkeepingDatabaseError

    msg = get_error_message(BookkeepingDatabaseError("commit_entry", "Cannot create entry in locked/closed fiscal period"))
    assert msg == "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."

  def test_accounts_not_in_chart_error_instance_swedish_account_activation_message(self) -> None:
    from api.bookkeeping.service import AccountsNotInChartError

    assert get_error_message(AccountsNotInChartError(["1930"])) == "Följande konton behöver aktiveras: 1930"

  def test_cannot_reverse_storno_error_instance_registry_swedish_message(self) -> None:
    from api.bookkeeping.service import CannotReverseStornoError

    msg = get_error_message(CannotReverseStornoError("storno"))
    assert msg == "En stornering kan inte stornas. Om verifikationen makulerades av misstag, bokför den på nytt (kopiera originalet)."
    assert "Cannot reverse" not in msg

  def test_locale_en_on_a_typed_instance_registry_english_message(self) -> None:
    from api.bookkeeping.service import CannotReverseStornoError

    msg = get_error_message(CannotReverseStornoError("storno"), locale="en")
    assert msg == "A storno entry cannot be reversed. If the entry was cancelled by mistake, re-book it (copy the original)."

  def test_regression_plain_object_bare_envelope_with_a_swedish_message_passes_through_unchanged(self) -> None:
    msg = get_error_message({"code": "SOME_CODE", "message": "Kunde inte hantera fakturan. Försök igen."})
    assert msg == "Kunde inte hantera fakturan. Försök igen."


class TestUnknownCodeErrorInstancesNeverLeakRawText:
  def test_cannot_edit_non_draft_error_instance_registry_swedish_message(self) -> None:
    from api.bookkeeping.service import CannotEditNonDraftError

    msg = get_error_message(CannotEditNonDraftError("posted"))
    assert msg == "Endast utkast kan redigeras. Bokförda verifikationer rättas med storno."
    assert "Only draft entries" not in msg

  def test_cannot_edit_non_draft_envelope_registry_swedish_message(self) -> None:
    msg = get_error_message({"error": {"code": "CANNOT_EDIT_NON_DRAFT", "message": "Only draft entries can be edited"}})
    assert msg == "Endast utkast kan redigeras. Bokförda verifikationer rättas med storno."

  def test_econnrefused_error_transient_swedish_message_never_the_socket_string(self) -> None:
    msg = get_error_message(error_with("connect ECONNREFUSED 127.0.0.1:5432", code="ECONNREFUSED"))
    assert msg == "Kunde inte nå en extern tjänst. Försök igen om en stund."
    assert "127.0.0.1" not in msg

  def test_econnrefused_error_with_locale_en_registry_english_message(self) -> None:
    msg = get_error_message(error_with("connect ECONNREFUSED 127.0.0.1:5432", code="ECONNREFUSED"), locale="en")
    assert msg == "An upstream network call failed. Retry the same request after a short backoff."

  def test_error_with_an_unregistered_code_and_english_message_context_fallback_not_raw(self) -> None:
    msg = get_error_message(error_with("some upstream failure text", code="E_SOMETHING_WEIRD"), context="transaction")
    assert msg == "Kunde inte hantera transaktionen. Försök igen."
    assert "upstream failure" not in msg

  def test_error_wrapping_a_postgres_sqlstate_postgres_map_swedish_message(self) -> None:
    msg = get_error_message(error_with('duplicate key value violates unique constraint "invoices_pkey"', code="23505"))
    assert msg == "En post med samma uppgifter finns redan."
    assert "duplicate key" not in msg

  def test_error_with_an_unregistered_code_but_a_swedish_message_passes_through(self) -> None:
    err = error_with("Kunde inte hantera fakturan. Försök igen.", code="EXT_CUSTOM_CODE")
    assert get_error_message(err) == "Kunde inte hantera fakturan. Försök igen."


class TestEnglishLocaleUsesRegistryEnglish:
  def test_returns_the_registry_english_message_for_a_known_structured_code_instead_of_swedish(self) -> None:
    code = "FISCAL_PERIOD_NOT_FOUND"
    sv = get_error_message({"error": {"code": code, "message": "..."}})
    en = get_error_message({"error": {"code": code, "message": "..."}}, locale="en")
    assert re.search("[åäö]", sv, re.I)
    assert en != sv
    assert not re.search("[åäö]", en, re.I)
    assert "fiscal period" in en.lower()

  def test_leaves_the_swedish_default_locale_message_identical_to_before(self) -> None:
    assert get_error_message({"error": {"code": "CANNOT_REVERSE_NON_POSTED", "message": "..."}}) == "Endast bokförda verifikationer kan stornas."


class TestAccumulatedValidationDetails:
  def test_surfaces_the_specific_per_item_reasons_instead_of_the_generic_400_message(self) -> None:
    msg = get_error_message(
      {
        "error": "Valideringsfel: korrigera innan godkännande",
        "details": ["Anna Andersson: Bankuppgifter saknas (clearingnummer och/eller kontonummer)"],
        "warnings": [],
      },
      context="salary",
      status_code=400,
    )
    assert "Anna Andersson" in msg
    assert "Bankuppgifter saknas" in msg
    assert "Valideringsfel" in msg
    assert msg != "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."

  def test_joins_multiple_items_and_caps_the_list_with_an_overflow_hint(self) -> None:
    details = [f"Anställd {i + 1}: Bankuppgifter saknas" for i in range(7)]
    msg = get_error_message({"error": "Valideringsfel", "details": details}, status_code=400)
    assert "Anställd 1" in msg
    assert "Anställd 5" in msg
    assert "•" in msg
    assert "(+2 till)" in msg
    assert "Anställd 6" not in msg

  @at_pin("the pin's 400 sentence")
  def test_ignores_a_non_string_details_array_and_falls_through_to_the_status_fallback(self) -> None:
    assert (
      get_error_message({"error": "oklart fel", "details": [{"x": 1}]}, status_code=400) == "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
    )


class TestPaymentFileRouteMessagesSurface:
  def test_surfaces_a_saknar_bankkontouppgifter_message_instead_of_the_generic_400(self) -> None:
    msg = get_error_message({"error": "2 anställd(a) saknar bankkontouppgifter"}, context="salary", status_code=400)
    assert msg == "2 anställd(a) saknar bankkontouppgifter"

  def test_surfaces_a_kravs_message_instead_of_the_generic_400(self) -> None:
    msg = get_error_message({"error": "Momsregistreringsnummer krävs när företaget är momsregistrerat (ML 17 kap. 24 §)"}, context="settings", status_code=400)
    assert "krävs" in msg
    assert msg != "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."

  def test_surfaces_the_missing_company_bank_account_message(self) -> None:
    msg = get_error_message(
      {
        "error": "Företagets bankkonto (clearingnummer och kontonummer) saknas i företagsinställningar. Fyll i det under Inställningar → Fakturering för att skapa betalfil."
      },
      context="salary",
      status_code=400,
    )
    assert "Företagets bankkonto" in msg
    assert msg != "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."


class TestExistingPatternsStillWork:
  def test_regex_match_for_entry_date_outside_fiscal_period_on_plain_string(self) -> None:
    assert get_error_message('Entry date 2024-06-15 is outside fiscal period "FY 2025"') == "Datumet ligger utanför det valda räkenskapsåret."

  def test_regex_match_for_locked_closed_fiscal_period_on_plain_string(self) -> None:
    assert (
      get_error_message("Cannot create entry in locked/closed fiscal period")
      == "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."
    )

  def test_swedish_message_passes_through_unchanged(self) -> None:
    assert get_error_message("Bokföringen är låst t.o.m. 2024-12-31.") == "Bokföringen är låst t.o.m. 2024-12-31."

  def test_falls_through_to_context_fallback_when_no_pattern_matches(self) -> None:
    assert get_error_message("Random English error", context="transaction") == "Kunde inte hantera transaktionen. Försök igen."

  @at_pin("the pin's 404 sentence")
  def test_falls_through_to_http_status_map(self) -> None:
    assert get_error_message(None, status_code=404) == "Det gick inte att hitta. Det kan ha tagits bort: ladda om sidan."

  @at_pin("the pin's generic sentence")
  def test_falls_through_to_generic_message(self) -> None:
    assert get_error_message(None) == "Något gick fel. Försök igen, och kontakta support om det fortsätter."


# Client handlers must hand get_error_message the PARSED RESPONSE BODY plus the HTTP status, never
# `Exception(body["error"])`: on the envelope path `body["error"]` is an object, which stringifies to
# "[object Object]" in JS, matches nothing, and loses the route's reason and the status.
ENVELOPE: dict[str, Any] = {
  "error": {
    "code": "TARGET_PERIOD_LOCKED",
    "message": "Räkenskapsperioden för det valda datumet är låst (t.o.m. 2026-03-31). Lås upp perioden för att flytta verifikationen dit.",
    "message_en": "The fiscal period for the selected date is locked.",
    "requestId": "req_00000000-0000-4000-8000-000000000000",
    "details": {"lockDate": "2026-03-31"},
  }
}


class TestApiResponseBodyVsAnErrorOfBodyError:
  def test_the_parsed_body_plus_status_code_resolves_the_envelope_reason(self) -> None:
    msg = get_error_message(ENVELOPE, status_code=409)
    assert "låst" in msg
    assert "2026-03-31" in msg
    assert msg != "Något gick fel. Försök igen, och kontakta support om det fortsätter."

  def test_the_inner_error_object_alone_also_resolves(self) -> None:
    msg = get_error_message(ENVELOPE["error"], status_code=409)
    assert "låst" in msg
    assert msg != "Något gick fel. Försök igen, och kontakta support om det fortsätter."

  def test_a_payload_too_large_rejection_says_so_with_no_body_to_read(self) -> None:
    assert get_error_message(None, status_code=413) == "Filen är för stor för att skickas. Försök igen med en mindre fil."
    assert get_error_message(None, status_code=413, locale="en") == "The file is too large to send. Try again with a smaller file."

  def test_an_error_of_body_error_stringifies_the_envelope_to_object_object(self) -> None:
    # The defect in one line: JS's Error constructor calls String() on the object.
    from api.common.js_error import js_str

    assert js_str(ENVELOPE["error"]) == "[object Object]"

  @at_pin("the pin's generic sentence")
  def test_an_error_of_body_error_discards_the_reason_and_yields_the_generic_fallback(self) -> None:
    assert get_error_message(Exception("[object Object]")) == "Något gick fel. Försök igen, och kontakta support om det fortsätter."

  def test_an_error_of_body_error_is_not_rescued_by_passing_status_code_either(self) -> None:
    msg = get_error_message(Exception("[object Object]"), status_code=409)
    assert msg == "En konflikt uppstod. Ladda om sidan och försök igen."
    assert "2026-03-31" not in msg

  def test_the_same_call_handles_the_deprecated_bare_error_string_shape(self) -> None:
    assert get_error_message({"error": "Du har endast läsbehörighet i detta företag."}, status_code=403) == "Du har endast läsbehörighet i detta företag."

  def test_a_typed_configuration_gap_envelope_yields_the_registry_text_per_locale(self) -> None:
    config_gap = {
      "error": {
        "code": "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED",
        "message": "Lönemodulen är inte konfigurerad: krypteringsnyckeln för personnummer (PERSONNUMMER_ENCRYPTION_KEY) saknas i driftmiljön. Kontakta supporten.",
        "message_en": "Payroll is not configured: the personal-number encryption key (PERSONNUMMER_ENCRYPTION_KEY) is missing from the deployment environment. Contact support.",
        "requestId": "req_00000000-0000-4000-8000-000000000001",
      }
    }
    sv = get_error_message(config_gap, context="salary", status_code=503, locale="sv")
    assert sv == config_gap["error"]["message"]
    en = get_error_message(config_gap, context="salary", status_code=503, locale="en")
    assert en == config_gap["error"]["message_en"]
    assert not re.search("tillfälligt", sv, re.I)
    assert not re.search("temporarily", en, re.I)

  @at_pin("the pin's 403 sentence")
  def test_the_same_call_handles_an_unparseable_body_via_status_code(self) -> None:
    assert get_error_message(None, status_code=403) == "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet."

  def test_english_locale_gets_message_en_from_the_envelope_not_the_swedish_prose(self) -> None:
    msg = get_error_message(ENVELOPE, status_code=409, locale="en")
    assert "Räkenskapsperioden" not in msg
    assert msg != "Something went wrong. Try again, and contact support if it keeps happening."


class TestSwedishHeuristicCoversRealRouteSentences:
  def test_hittades_inte_passes_through_verbatim_instead_of_the_404_map_sentence(self) -> None:
    body = {"error": "Skattekonto-transaktionen hittades inte.", "code": "TRANSACTION_NOT_FOUND"}
    assert get_error_message(body, status_code=404) == "Skattekonto-transaktionen hittades inte."

  def test_ar_redan_bokford_passes_through_verbatim_instead_of_the_409_map_sentence(self) -> None:
    assert get_error_message({"error": "Transaktionen är redan bokförd.", "code": "ALREADY_BOOKED"}, status_code=409) == "Transaktionen är redan bokförd."

  def test_kan_inte_passes_through_verbatim(self) -> None:
    body = {"error": "Verifikatet är makulerat och kan inte matchas.", "code": "INVALID_CANDIDATE"}
    assert get_error_message(body, status_code=422) == "Verifikatet är makulerat och kan inte matchas."

  def test_last_eller_saknad_rakenskapsperiod_survives_a_status_423_that_has_no_map_entry(self) -> None:
    body = {"error": "Datumet 2026-01-15 ligger i en låst eller saknad räkenskapsperiod. Lås upp perioden eller hoppa över raden.", "code": "PERIOD_LOCKED"}
    msg = get_error_message(body, status_code=423)
    assert "låst eller saknad räkenskapsperiod" in msg
    assert msg != "Något gick fel. Försök igen, och kontakta support om det fortsätter."

  @at_pin("the pin's 500 sentence")
  def test_an_english_body_still_falls_to_the_status_map_not_passthrough(self) -> None:
    assert (
      get_error_message({"error": "Extension context required"}, status_code=500)
      == "Ett oväntat fel uppstod. Försök igen om en stund, och kontakta support om det fortsätter."
    )

  def test_the_0_verifikationer_import_guard_sentence_passes_through_verbatim(self) -> None:
    thrown = Exception(
      "Importen skapade 0 verifikationer: markerar som misslyckad så filen kan importeras om utan replace/undo. Granska varningarna för att se vilka konton som behöver mappas."
    )
    msg = get_error_message(thrown)
    assert "0 verifikationer" in msg
    assert msg != "Något gick fel. Försök igen, och kontakta support om det fortsätter."


class TestAuthErrorPatterns:
  def test_maps_signups_not_allowed_for_this_instance_to_the_closed_installation_message(self) -> None:
    # An auth error carrying a code the structured registry does not know.
    auth_error = error_with("Signups not allowed for this instance", code="signup_disabled", status=422)
    assert (
      get_error_message(auth_error, context="auth")
      == "Kontoregistrering är avstängd på den här installationen. Kontakta den som bjöd in dig eller din administratör för att få ett konto."
    )

  def test_maps_a_plain_signups_not_allowed_string_as_well(self) -> None:
    assert "avstängd på den här installationen" in get_error_message("Signups not allowed for this instance", context="auth")

  def test_maps_error_sending_invite_email_to_the_smtp_guidance_message(self) -> None:
    auth_error = error_with("Error sending invite email", code="unexpected_failure", status=500)
    assert (
      get_error_message(auth_error, context="auth", status_code=502)
      == "E-postmeddelandet kunde inte skickas av autentiseringstjänsten. Kontrollera installationens SMTP-inställningar och försök igen."
    )


class TestGetProviderResourceForbiddenMessage:
  def test_builds_on_the_registry_copy_and_appends_the_providers_own_sentence(self) -> None:
    msg = get_provider_resource_forbidden_message("Saknar behörighet för leverantörsregister.")
    assert msg.startswith(entry("PROVIDER_RESOURCE_FORBIDDEN").message_sv)
    assert 'Leverantörens svar: "Saknar behörighet för leverantörsregister."' in msg

  def test_falls_back_to_the_base_sentence_alone_when_the_provider_sent_an_opaque_body(self) -> None:
    found = entry("PROVIDER_RESOURCE_FORBIDDEN")
    assert get_provider_resource_forbidden_message(None) == found.message_sv
    assert get_provider_resource_forbidden_message("   ") == found.message_sv
    assert get_provider_resource_forbidden_message(None, "en") == found.message_en

  def test_never_tells_the_user_to_reconnect(self) -> None:
    assert not re.search("återanslut för att fortsätta", get_provider_resource_forbidden_message(None), re.I)


def payment_envelope(currency: Any = None) -> dict[str, Any]:
  error: dict[str, Any] = {
    "code": "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING",
    "message": entry("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING").message_sv,
    "message_en": entry("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING").message_en,
  }
  if currency is not None:
    error["details"] = {"currency": currency}
  return {"error": error}


class TestInvoiceSendPaymentAccountMissing:
  @at_pin("the invoice settings path at the pin", PAYMENT_ACCOUNTS)
  def test_sek_invoice_names_bankgiro_plusgiro_swish_not_a_currency_account(self) -> None:
    msg = get_error_message(payment_envelope("SEK"), status_code=400)
    assert "bankgiro" in msg
    assert "Inställningar → Försäljning → Fakturor" in msg
    assert not re.search("valuta", msg, re.I)

  def test_eur_invoice_asks_for_an_iban_account_for_eur(self) -> None:
    msg = get_error_message(payment_envelope("EUR"), status_code=400)
    assert "EUR" in msg
    assert "IBAN" in msg

  @at_pin("the invoice settings path at the pin", PAYMENT_ACCOUNTS)
  def test_english_locale_gets_the_currency_specific_english_text(self) -> None:
    msg = get_error_message(payment_envelope("SEK"), status_code=400, locale="en")
    assert "bankgiro" in msg
    assert "Settings → Sales → Invoices" in msg
    assert not re.search("currency", msg, re.I)

  def test_without_a_currency_in_details_falls_back_to_the_registry_text(self) -> None:
    # The original case's first half: no currency in details never reaches the invoicing stub.
    assert get_error_message(payment_envelope(), status_code=400) == entry("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING").message_sv

  def test_without_a_currency_in_details_falls_back_to_the_registry_text_unknown_currency(self) -> None:
    # The same case's second half: a currency with no payment account kind is asked of the invoicing stub.
    assert get_error_message(payment_envelope("JPY"), status_code=400) == entry("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING").message_sv

  def test_preview_surfaces_whole_body_plus_invoice_context_still_yields_the_specific_text(self) -> None:
    msg = get_error_message(payment_envelope("SEK"), status_code=400, context="invoice", locale="sv")
    assert "bankgiro" in msg
    assert msg != "Kunde inte hantera fakturan. Försök igen."
    assert get_error_message(Exception("[object Object]"), context="invoice") == "Kunde inte hantera fakturan. Försök igen."


class TestSwedishRouteMessagesWithoutAKeywordPassThrough:
  def test_shows_the_skattekonto_sync_reason_instead_of_the_generic_500_text(self) -> None:
    msg = get_error_message({"error": "Inget skattekonto är registrerat hos Skatteverket."}, status_code=500)
    assert msg == "Inget skattekonto är registrerat hos Skatteverket."

  @pytest.mark.parametrize(
    "text",
    [
      "Datumet ligger utanför det valda räkenskapsåret.",
      "Rättelsen motsvarar ingen ekonomisk händelse: det finns inget att rätta.",
      "Funktionen är inte implementerad ännu.",
    ],
  )
  def test_passes_through(self, text: str) -> None:
    assert get_error_message({"error": text}, status_code=400) == text
    assert get_error_message({"message": text}, status_code=400) == text

  @at_pin("the pin's 500 sentence")
  def test_still_hides_english_and_technical_text_behind_the_status_context_fallback(self) -> None:
    server_error = "Ett oväntat fel uppstod. Försök igen om en stund, och kontakta support om det fortsätter."
    assert get_error_message({"error": "Failed to fetch customer"}, status_code=500) == server_error
    assert get_error_message({"error": 'TypeError: Cannot read properties of undefined (reading "id")'}, status_code=500) == server_error
    # Swedish words next to a leak are still a leak.
    assert get_error_message({"error": "Kontot är trasigt: TypeError: x is not a function"}, status_code=500) == server_error
    assert get_error_message({"error": 'Det gick inte att läsa relation "public.invoices"'}, status_code=500) == server_error

  def test_looks_like_user_facing_swedish_scores_on_aao_a_strong_word_or_two_weak_ones_never_on_english(self) -> None:
    assert looks_like_user_facing_swedish("Inget skattekonto är registrerat hos Skatteverket.") is True
    assert looks_like_user_facing_swedish("Det finns inget att rätta.") is True
    assert looks_like_user_facing_swedish("Kopplingen misslyckades.") is True
    assert looks_like_user_facing_swedish("Ingen fil bifogad.") is True
    assert looks_like_user_facing_swedish("Kan hittas med den.") is True  # two weak words
    assert looks_like_user_facing_swedish("Not found") is False
    assert looks_like_user_facing_swedish("Request failed with status 500") is False
    assert looks_like_user_facing_swedish("Invalid input: expected string, received undefined") is False
    assert looks_like_user_facing_swedish("") is False
    # A lone weak word is not enough ("till" is also English).
    assert looks_like_user_facing_swedish("Redirect till /login") is False
    assert looks_like_user_facing_swedish("Set the value for det") is False

  def test_every_message_sv_in_the_structured_error_registry_passes_the_combined_test(self) -> None:
    failing = [code for code in list_error_codes() if not is_swedish_user_message(entry(code).message_sv)]
    assert failing == []


class TestSieImportUnsupportedAccountClass:
  def test_names_the_accounts_from_the_details_in_swedish_and_points_at_2999_for_class_9(self) -> None:
    body = {
      "error": {
        "code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS",
        "message": "Konton med belopp måste mappas till konton 1000-8999 före import.",
        "details": {"account_numbers": ["9999"]},
      }
    }
    sv = get_error_message(body)
    assert "Målkonto 9999 ligger utanför 1000-8999" in sv
    assert "2999 OBS-konto" in sv
    assert "Målkontona 9998, 9999 ligger" in get_error_message({"error": {**body["error"], "details": {"account_numbers": ["9998", "9999"]}}})

  def test_does_not_send_the_user_to_a_page_outside_their_flow(self) -> None:
    sv = get_error_message({"error": {"code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", "message": "x", "details": {"account_numbers": ["9998"]}}})
    assert "Import, SIE-fil" not in sv
    assert "i kontomappningen" in sv

  def test_falls_back_to_the_registry_sentence_without_details(self) -> None:
    msg = get_error_message(
      {"error": {"code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", "message": "Konton med belopp måste mappas till konton 1000-8999 före import."}}
    )
    assert "1000-8999" in msg


class TestPt409DatabaseRefusals:
  def test_names_a_registered_refusal_from_a_raw_database_error_in_either_locale(self) -> None:
    err = {"code": "PT409", "message": "CASH_ACCOUNT_OPERATION_BUSY"}
    assert get_error_message(err) == entry("CASH_ACCOUNT_OPERATION_BUSY").message_sv
    assert get_error_message(err, locale="en") == entry("CASH_ACCOUNT_OPERATION_BUSY").message_en

  def test_names_a_registered_refusal_from_a_forwarded_envelope(self) -> None:
    assert get_error_message({"error": {"code": "PT409", "message": "BANK_BOOKING_SETTLEMENT_CHANGED"}}) == entry("BANK_BOOKING_SETTLEMENT_CHANGED").message_sv

  def test_names_a_refusal_carried_by_a_raised_bookkeeping_database_error(self) -> None:
    from api.bookkeeping.service import BookkeepingDatabaseError

    err = BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_SETTLEMENT_CHANGED", "PT409")
    assert get_error_message(err) == entry("BANK_BOOKING_SETTLEMENT_CHANGED").message_sv

  def test_tells_the_user_to_save_the_account_picker_again_when_the_bank_route_cannot_be_resolved(self) -> None:
    err = {"code": "PT409", "message": "BANK_INGEST_ROUTE_UNRESOLVED"}
    assert get_error_message(err) == entry("BANK_INGEST_ROUTE_UNRESOLVED").message_sv
    assert "Välj konton" in get_error_message(err)
    assert get_error_message(err, locale="en") == entry("BANK_INGEST_ROUTE_UNRESOLVED").message_en

  def test_keeps_the_generic_conflict_for_an_unregistered_name_never_echoing_it(self) -> None:
    assert get_error_message({"code": "PT409", "message": "SOME_UNREGISTERED_REFUSAL"}) == "En konflikt uppstod. Ladda om sidan och försök igen."


class TestRegressionGetResponseErrorMessageFallsBackWhenTheLookupRaises:
  @pytest.mark.asyncio
  async def test_a_raising_message_lookup_falls_back_to_the_status_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # The TS's try wraps both `response.json()` and `getErrorMessage(body, ...)`.
    import api.common.error_messages as em
    from api.common.port_stub import PortStub

    real = em.get_error_message

    def raising(error: Any, **kw: Any) -> str:
      if error is not None:
        raise PortStub("test")
      return real(error, **kw)

    monkeypatch.setattr(em, "get_error_message", raising)

    class Response:
      status_code = 404

      def json(self) -> Any:
        return {"error": "x"}

    assert await em.get_response_error_message(Response()) == real(None, status_code=404, locale="sv")


class TestJsStringSemantics:
  """Array.prototype.join and String.prototype.slice as the TS ran them (expected values recorded from Node with
  docs/port/tools/parity/run.mjs on src/lib/errors/get-error-message.ts getErrorMessage)."""

  def test_accounts_not_in_chart_joins_null_and_undefined_as_empty(self) -> None:
    from api.common.js_error import UNDEFINED

    msg = get_error_message({"error": {"code": "ACCOUNTS_NOT_IN_CHART", "message": "...", "account_numbers": ["1930", None, UNDEFINED, "2641"]}})
    assert msg == "Följande konton behöver aktiveras: 1930, , , 2641"

  def test_sie_unsupported_account_class_joins_null_as_empty(self) -> None:
    tail = " ligger utanför 1000-8999 och kan inte ta emot belopp i balans- och resultatrapporterna. Välj ett konto i 1000-8999 i kontomappningen och försök igen (observationskonton i klass 9 hör hemma på 2999 OBS-konto)."
    two = get_error_message({"error": {"code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", "message": "x", "details": {"account_numbers": [None, "9100"]}}})
    assert two == "Målkontona , 9100" + tail
    one = get_error_message({"error": {"code": "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", "message": "x", "details": {"account_numbers": [None]}}})
    assert one == "Målkonto " + tail

  def test_validation_issue_field_and_message_cut_by_utf16_code_units(self) -> None:
    emoji = "\U0001f600"
    issue = {"field": "f" * 119 + emoji + "y", "message": "a" * 499 + emoji + "b"}
    msg = get_error_message({"error": {"code": "VALIDATION_ERROR", "message": "Ogiltig data", "details": {"issues": [issue]}}})
    assert msg == "f" * 119 + "\ud83d: " + "a" * 499 + "\ud83d"

  def test_cut_field_no_longer_ends_with_target_account(self) -> None:
    emoji = "\U0001f600"
    issue = {"field": emoji * 59 + "z" + emoji + "targetAccount", "message": "Kontonummer måste vara 4 siffror"}
    msg = get_error_message({"error": {"code": "VALIDATION_ERROR", "message": "Ogiltig data", "details": {"issues": [issue]}}})
    assert msg == emoji * 59 + "z\ud83d: Kontonummer måste vara 4 siffror"


# ── The f55bc8614 pin's new cases (platform.delta.04): behind_pin on the errors subjects, see errors_at_pin.py ──


class TestThePayingAccountOfAPaymentFile:
  """crm#1483"""

  BODY = {
    "error": {
      "code": "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS",
      "message": "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor.",
      "message_en": "The payment file pays from Företagskonto (1930), but the account has no IBAN. Fill in its IBAN under Settings → Invoices, Bank accounts for customer invoices.",
    }
  }

  @at_pin("the composed English of a payment file refusal")
  def test_shows_the_sentence_naming_the_account_in_an_english_ui_not_the_registry_line(self) -> None:
    assert get_error_message(self.BODY, locale="en", status_code=422) == self.BODY["error"]["message_en"]

  def test_keeps_the_registry_line_in_english_when_the_refusal_composed_none_an_lb_file_without_bankgiro(self) -> None:
    lb = {"error": {"code": "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS", "message": "x"}}
    assert get_error_message(lb, locale="en", status_code=422) == entry("SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS").message_en


class TestAMailboxSendRefusedWhileSendingIsNotActive:
  BODY = {
    "error": {
      "code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE",
      "message": "Kivra nekade att Accounted skickar för företaget, eftersom företaget redan skickar via Kivra genom en annan tjänst.",
      "message_en": "Kivra declined to let Accounted send for the company, since the company already sends through Kivra via another service.",
      "details": {"state": "rejected"},
    }
  }

  def test_shows_the_sentence_for_where_sending_stands_in_either_language(self) -> None:
    assert get_error_message(self.BODY, locale="sv", status_code=409) == self.BODY["error"]["message"]
    assert get_error_message(self.BODY, locale="en", status_code=409) == self.BODY["error"]["message_en"]


class TestExistingPatternsAtThePin:
  @at_pin("COLLECTION_CASE_OPEN")
  def test_explains_the_refusal_to_cancel_an_invoice_with_an_open_collection_case(self) -> None:
    db_error = error_with("COLLECTION_CASE_OPEN: withdraw the open collection case before cancelling the invoice", code="23514")
    assert get_error_message(db_error) == "Fakturan har ett öppet inkassoärende. Återkalla ärendet på fakturan innan du makulerar den."

  @at_pin("the 504 and 408 sentences")
  def test_says_a_platform_timeout_504_408_is_worth_waiting_for_not_the_generic_line(self) -> None:
    # A function past its time limit answers 504 from the platform with a plain-text body: only the status reaches
    # the reader.
    assert get_error_message(None, status_code=504) == "Det tog för lång tid att få svar. Försök igen om en stund."
    assert get_error_message("An error occurred with your deployment", status_code=504, locale="en") == "The answer took too long. Please try again shortly."
    assert re.match(r"Det tog för lång tid att skicka", get_error_message(None, status_code=408))


def _si_create_reasons() -> dict[str, Any]:
  return pin_value(structured_errors, "SI_CREATE_INVALID_INPUT_REASONS")


def _si_envelope(details: Any = None) -> dict[str, Any]:
  generic = entry("SI_CREATE_INVALID_INPUT")
  error: dict[str, Any] = {"code": "SI_CREATE_INVALID_INPUT", "message": generic.message_sv, "message_en": generic.message_en}
  if details is not None:
    error["details"] = details
  return {"error": error}


def _body(response: Any) -> Any:
  return json.loads(bytes(response.body))


@at_pin("SI_CREATE_INVALID_INPUT_REASONS")
class TestSiCreateInvalidInputNamesTheRule:
  """#96, crm#1377: every SI_CREATE_INVALID_INPUT showed "Ogiltig kombination av fakturafält", so the customer could
  not tell which rule refused the save."""

  def test_shows_the_reasons_own_swedish_sentence_and_the_english_one_for_an_english_ui(self) -> None:
    reasons = _si_create_reasons()
    body = _si_envelope({"reason": "accrual_requires_accrual_method"})
    assert get_error_message(body, context="supplier_invoice", status_code=400) == reasons["accrual_requires_accrual_method"]["message_sv"]
    assert get_error_message(body, locale="en") == reasons["accrual_requires_accrual_method"]["message_en"]

  def test_keeps_the_registry_sentence_without_a_reason_or_for_one_it_does_not_list(self) -> None:
    _si_create_reasons()
    generic = entry("SI_CREATE_INVALID_INPUT")
    assert get_error_message(_si_envelope(), status_code=400) == generic.message_sv
    assert get_error_message(_si_envelope({"reason": "something_new"}), status_code=400) == generic.message_sv
    assert get_error_message(_si_envelope({"reason": "toString"}), status_code=400) == generic.message_sv
    assert get_error_message(_si_envelope({"reason": "something_new"}), locale="en") == generic.message_en

  def test_every_reason_has_a_swedish_sentence_the_toast_keeps_and_an_english_one_without_dashes(self) -> None:
    generic = entry("SI_CREATE_INVALID_INPUT")
    for reason, messages in _si_create_reasons().items():
      assert messages["message_sv"] != generic.message_sv, reason
      assert not re.search("[–—]", messages["message_sv"]), reason
      assert not re.search("[–—]", messages["message_en"]), reason
      assert len(messages["message_sv"]) < 220, reason

  def test_the_rest_envelope_carries_the_reasons_sentences_in_message_and_message_en(self) -> None:
    reasons = _si_create_reasons()
    res = error_response_from_code("SI_CREATE_INVALID_INPUT", LOG, details={"reason": "vat_on_non_vat_registered"})
    body = _body(res)
    assert res.status_code == 400
    assert body["error"]["details"] == {"reason": "vat_on_non_vat_registered"}
    assert body["error"]["message"] == reasons["vat_on_non_vat_registered"]["message_sv"]
    assert body["error"]["message_en"] == reasons["vat_on_non_vat_registered"]["message_en"]
    # The dashboard toast reads the same envelope.
    assert get_error_message(body, context="supplier_invoice", status_code=400) == body["error"]["message"]

  def test_the_rest_envelope_keeps_the_registry_sentence_for_an_unlisted_reason_and_an_authored_one_over_the_reason(self) -> None:
    _si_create_reasons()
    generic = entry("SI_CREATE_INVALID_INPUT")
    unlisted = _body(error_response_from_code("SI_CREATE_INVALID_INPUT", LOG, details={"reason": "pg_check"}))
    assert unlisted["error"]["message"] == generic.message_sv
    assert unlisted["error"]["message_en"] == generic.message_en
    authored = _body(
      error_response_from_code(
        "SI_CREATE_INVALID_INPUT", LOG, details={"reason": "vat_on_non_vat_registered"}, message_sv="Egen mening.", message_en="Own sentence."
      )
    )
    assert authored["error"]["message"] == "Egen mening."
    assert authored["error"]["message_en"] == "Own sentence."

  def test_an_mcp_refusal_thrown_with_a_reason_gets_the_swedish_sentence_and_keeps_its_own_english(self) -> None:
    reasons = _si_create_reasons()
    thrown = error_with("No line items were extracted (document total 100).", code="SI_CREATE_INVALID_INPUT", reason="lines_missing")
    structured = get_structured_error(thrown)
    assert structured.code == "SI_CREATE_INVALID_INPUT"
    assert structured.message_sv == reasons["lines_missing"]["message_sv"]
    assert structured.message_en == "No line items were extracted (document total 100)."


class TestSieImportOrgNumberMismatch:
  @staticmethod
  def _error() -> dict[str, Any]:
    return {
      "code": "SIE_IMPORT_ORG_NUMBER_MISMATCH",
      # What the route's envelope carries: the registry sentence.
      "message": entry("SIE_IMPORT_ORG_NUMBER_MISMATCH").message_sv,
      "details": {"file_org_number": "556677-8899", "company_org_number": "5599887766"},
    }

  @at_pin("SIE_IMPORT_ORG_NUMBER_MISMATCH")
  def test_names_both_numbers_in_swedish(self) -> None:
    assert (
      get_error_message({"error": self._error()})
      == "SIE-filen gäller organisationsnummer 556677-8899, men företaget har 5599887766. Kontrollera att det är rätt fil och rätt företag, och bekräfta för att importera ändå."
    )

  @at_pin("SIE_IMPORT_ORG_NUMBER_MISMATCH")
  def test_falls_back_to_the_registry_sentence_without_details_and_to_english_for_an_english_reader(self) -> None:
    error = self._error()
    assert get_error_message({"error": {"code": error["code"], "message": error["message"]}}) == entry("SIE_IMPORT_ORG_NUMBER_MISMATCH").message_sv
    assert get_error_message({"error": error}, locale="en") == entry("SIE_IMPORT_ORG_NUMBER_MISMATCH").message_en


@at_pin("getErrorMessage's caller fallback")
class TestTheCallerFallback:
  def test_answers_the_caller_sentence_when_nothing_in_the_error_is_readable(self) -> None:
    fallback = "Kunde inte nollställa året."
    assert get_error_message(None, fallback=fallback) == fallback  # type: ignore[call-arg]
    assert get_error_message({}, fallback=fallback) == fallback  # type: ignore[call-arg]
    # Raw English never reaches the user; the caller sentence does.
    assert get_error_message({"error": "Internal server error"}, fallback=fallback) == fallback  # type: ignore[call-arg]
    assert get_error_message(TypeError("x is undefined"), locale="en", fallback="Could not reset") == "Could not reset"  # type: ignore[call-arg]

  def test_still_prefers_a_readable_envelope_in_the_user_language_over_the_fallback(self) -> None:
    body = {
      "error": {
        "code": "FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH",
        "message": "Räkenskapsårets namn stämmer inte överens.",
        "message_en": "The fiscal year name does not match.",
      }
    }
    assert get_error_message(body, locale="sv", fallback="FB") == "Räkenskapsårets namn stämmer inte överens."  # type: ignore[call-arg]
    assert get_error_message(body, locale="en", fallback="FB") == "The fiscal year name does not match."  # type: ignore[call-arg]

  def test_ranks_a_known_http_status_above_the_fallback_and_ignores_a_blank_fallback(self) -> None:
    assert (
      get_error_message(None, status_code=403, fallback="FB")  # type: ignore[call-arg]
      == "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet."
    )
    assert get_error_message(None, fallback="  ") == get_error_message(None)  # type: ignore[call-arg]


class TestTheBanksOrganisationsnummerRefusals:
  """crm#1206"""

  @pytest.mark.parametrize("code", ["BANK_CONSENT_ORG_NUMBER_MISSING", "PAYMENT_ORG_NUMBER_MISSING"])
  @at_pin("the organisationsnummer refusals")
  def test_says_what_is_missing_and_where_it_is_filled_in_never_the_generic_sentence(self, code: str) -> None:
    body = {"error": {"code": code, "message": "x", "details": {"field": "org_number", "reason": "missing"}}}
    sv = get_error_message(body)
    assert "organisationsnummer saknas" in sv
    assert "Inställningar, Företaget, Företagsuppgifter" in sv
    assert sv != entry("VALIDATION_ERROR").message_sv
    assert "Settings, Company, Company details" in get_error_message(body, locale="en")


class TestFiscalYearRefusalsInAnEnglishUi:
  """accounted#18: the fiscal-year dialog reads its refusals in the UI locale."""

  BLOCKED = {
    "error": {
      "code": "FISCAL_PERIOD_DATES_BLOCKED",
      "message": "Datumen kan inte ändras. En bokförd verifikation ligger utanför de nya datumen: A1 (2025-04-24). "
      + "Bokföringen är låst t.o.m. 2025-06-30 och ändringen rör dagar i den låsta delen. Flytta låsdatumet först.",
      "details": {
        "blockers": [
          {"code": "entries_outside", "message_sv": "En bokförd verifikation ligger utanför de nya datumen: A1 (2025-04-24).", "count": 1},
          {
            "code": "company_lock_date",
            "message_sv": "Bokföringen är låst t.o.m. 2025-06-30 och ändringen rör dagar i den låsta delen. Flytta låsdatumet först.",
          },
        ]
      },
    }
  }

  @at_pin("FISCAL_PERIOD_DATES_BLOCKED in English")
  def test_keeps_the_named_blockers_after_the_english_lead_never_the_agent_text(self) -> None:
    msg = get_error_message(self.BLOCKED, locale="en")
    assert msg == (
      "The dates cannot be changed: something in the fiscal year would be affected. The name can still be changed. "
      + "En bokförd verifikation ligger utanför de nya datumen: A1 (2025-04-24). "
      + "Bokföringen är låst t.o.m. 2025-06-30 och ändringen rör dagar i den låsta delen. Flytta låsdatumet först."
    )
    assert "details." not in msg

  def test_reads_the_thrown_swedish_sentence_unchanged_in_a_swedish_ui(self) -> None:
    assert get_error_message(self.BLOCKED, locale="sv") == self.BLOCKED["error"]["message"]

  @at_pin("FISCAL_PERIOD_DATES_BLOCKED in English")
  def test_falls_back_to_the_english_lead_when_no_blocker_is_named(self) -> None:
    assert (
      get_error_message({"error": {"code": "FISCAL_PERIOD_DATES_BLOCKED", "message": "Datumen kan inte ändras."}}, locale="en")
      == "The dates cannot be changed: something in the fiscal year would be affected. The name can still be changed."
    )

  @pytest.mark.parametrize(
    "code",
    [
      pytest.param("FISCAL_PERIOD_INVALID_DATES", marks=errors_at_pin("the fiscal-year English written for a person")),
      pytest.param("FISCAL_PERIOD_START_NOT_FIRST_OF_MONTH", marks=errors_at_pin("the fiscal-year English written for a person")),
      pytest.param("FISCAL_PERIOD_END_NOT_MONTH_END", marks=errors_at_pin("the fiscal-year English written for a person")),
      pytest.param("FISCAL_PERIOD_TOO_LONG", marks=errors_at_pin("the fiscal-year English written for a person")),
      "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR",
      pytest.param("FISCAL_PERIOD_NOT_CONTIGUOUS", marks=errors_at_pin("the fiscal-year English written for a person")),
      pytest.param("FISCAL_PERIOD_OVERLAP", marks=errors_at_pin("the fiscal-year English written for a person")),
      pytest.param("FISCAL_PERIOD_DATES_BLOCKED", marks=errors_at_pin("the fiscal-year English written for a person")),
      "FISCAL_PERIOD_UPDATE_CLOSED",
      "FISCAL_PERIOD_UPDATE_LOCKED",
    ],
  )
  def test_the_english_is_written_for_a_person_the_agent_pointers_live_in_the_remediation(self, code: str) -> None:
    found = get_error_entry(code)
    assert found is not None and found.message_en
    assert not re.search(r"details\.|period_start|period_end", found.message_en)


class TestTargetPeriodClosed:
  """crm#1290: a storno or rättelse of a verifikat in a year closed with a year-end closing. The registry sentence is
  the one answer in both locales and names both paths."""

  @staticmethod
  def _route_body() -> Any:
    res = error_response(TargetPeriodClosedError("2026-04-21"), LOG)
    assert res.status_code == 409
    return _body(res)

  @at_pin("TARGET_PERIOD_CLOSED's copy")
  def test_the_route_answer_reads_as_the_registry_sentence_in_swedish_with_both_ways_forward(self) -> None:
    msg = get_error_message(self._route_body(), status_code=409, context="journal_entry")
    assert msg == entry("TARGET_PERIOD_CLOSED").message_sv
    assert "inte undertecknad, fastställd eller inskickad" in msg
    assert "företagets ägare öppna året igen under Inställningar → Bokföring → Räkenskapsår" in msg
    assert "Rätta rader: stornot och det rättade verifikatet bokförs då i första öppna period" in msg
    assert not re.search(r"kan inte (åter)?öppnas", msg)

  @at_pin("TARGET_PERIOD_CLOSED's copy")
  def test_the_route_answer_reads_as_the_registry_sentence_in_english(self) -> None:
    msg = get_error_message(self._route_body(), status_code=409, locale="en")
    assert msg == entry("TARGET_PERIOD_CLOSED").message_en
    assert "Settings → Bookkeeping → Fiscal years" in msg
    assert not re.search(r"cannot be reopened", msg, re.I)

  @at_pin("TARGET_PERIOD_CLOSED's copy")
  def test_the_typed_error_itself_resolves_to_the_same_sentence(self) -> None:
    assert get_error_message(TargetPeriodClosedError("2026-04-21")) == entry("TARGET_PERIOD_CLOSED").message_sv

  @at_pin("TARGET_PERIOD_CLOSED's remediation")
  def test_tells_agents_not_to_unlock_and_how_to_correct_instead(self) -> None:
    remediation = entry("TARGET_PERIOD_CLOSED").remediation
    assert remediation is not None
    assert remediation["tool"] == "gnubok_correct_entry"
    assert re.search(r"do not unlock", remediation["description"], re.I)
    assert re.search(r"signed, adopted or filed", remediation["description"])
    assert re.search(r"no API or MCP door", remediation["description"])

  @at_pin("PERIOD_UNLOCK_CLOSED and PERIOD_REOPEN_NOT_EXTERNAL")
  def test_the_unlock_and_reopen_refusals_for_a_closed_year_name_the_same_way_on(self) -> None:
    for code in ("PERIOD_UNLOCK_CLOSED", "PERIOD_REOPEN_NOT_EXTERNAL"):
      found = entry(code)
      assert "Inställningar → Bokföring → Räkenskapsår" in found.message_sv, code
      assert "nya verifikat i det öppna räkenskapsåret" in found.message_sv, code
      assert "Settings → Bookkeeping → Fiscal years" in found.message_en, code
      assert "supporten" not in found.message_sv, code


_HOLDS = ("BANK_SYNC_COOLDOWN", "BANK_RATE_LIMITED", "BANK_THROTTLED")
_FIELD_NAME = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")
_NEXT = "2026-11-11T14:43:00.000Z"  # 15:43 in Stockholm


def _hold_envelope(code: str, details: dict[str, Any]) -> Any:
  return _body(error_response_from_code(code, LOG, details=details))


class TestABankSyncHeldBackSaysWhen:
  """BANK_SYNC_COOLDOWN, BANK_RATE_LIMITED, BANK_THROTTLED: the envelope the session sync route answers, as the Synka
  nu button hands it over. Inside the cooldown the registry sentence pointed at a field."""

  @at_pin("the hold's time read out of the envelope")
  def test_reads_the_time_out_of_the_envelope_instead_of_naming_the_field_in_both_languages(self) -> None:
    for code in ("BANK_SYNC_COOLDOWN", "BANK_RATE_LIMITED"):
      body = _hold_envelope(code, {"connection_id": "c-1", "next_allowed_at": _NEXT, "retry_after_seconds": 821})
      assert re.search(r"tidigast (\d{1,2} \w+\.? )?15:43\.", get_error_message(body)), code
      assert re.search(r"at (\d{1,2} \w+ )?15:43 \(Swedish time\) at the earliest", get_error_message(body, locale="en")), code

  @at_pin("no hold names a field")
  def test_no_hold_reaches_a_person_with_a_field_name_in_it_either_language_with_the_time_and_without(self) -> None:
    for code in _HOLDS:
      for details in ({"connection_id": "c-1", "next_allowed_at": _NEXT, "retry_after_seconds": 821}, {}):
        body = _hold_envelope(code, details)
        for locale in ("sv", "en"):
          assert not _FIELD_NAME.search(get_error_message(body, locale=locale)), f"{code} {locale} {details}"

  @at_pin("the holds' registry sentences")
  def test_without_a_time_the_swedish_registry_sentence_stands(self) -> None:
    for code in _HOLDS:
      assert get_error_message(_hold_envelope(code, {})) == entry(code).message_sv, code

  @at_pin("no Swedish bank sentence names a field")
  def test_no_swedish_sentence_for_a_bank_failure_names_a_field_of_the_answer(self) -> None:
    # A person reads the Swedish half as it is: a snake_case token in it is a field name meant for an agent, which
    # reads the English half and details.
    offenders = [
      code
      for code in list_error_codes()
      if (code.startswith(("BANK_", "OPEN_BANKING_"))) and _FIELD_NAME.search((get_error_entry(code) or entry("UNKNOWN_ERROR")).message_sv or "")
    ]
    assert offenders == []


_FAILURE_TEXTS_STUB = "api.open_banking.failure_text.OPEN_BANKING_FAILURE_TEXTS"


def _failure_texts() -> dict[str, dict[str, str]]:
  from api.open_banking.failure_text import OPEN_BANKING_FAILURE_TEXTS  # type: ignore[import-not-found]

  return OPEN_BANKING_FAILURE_TEXTS


def _provider_refusal(code: str, provider_code: str) -> Any:
  text = _failure_texts().get(provider_code)
  return _body(error_response_from_code(code, LOG, details={"provider_code": provider_code}, message_sv=text["sv"] if text else None))


@pytest.mark.needs_stub(_FAILURE_TEXTS_STUB)
@at_pin("a bank's refusal in the reader's language")
class TestABanksRefusalReadsInTheReadersLanguage:
  """BANK_PROVIDER_REFUSED, BANK_PROVIDER_UNAVAILABLE: the envelope the bank feed's session routes answer, the bank's
  code in details, its Swedish sentence as the message. OPEN_BANKING_FAILURE_TEXTS is banking's (banking.api.11)."""

  def test_names_what_the_bank_said_in_both_languages(self) -> None:
    # Swedbank, 2026-11-12: a BankID session from a cancelled attempt was still open.
    body = _provider_refusal("BANK_PROVIDER_REFUSED", "AUTHENTICATION_SESSION_ONGOING")
    assert get_error_message(body, locale="en") == "Another login session is already in progress. Wait a few minutes and try again."
    assert get_error_message(body, locale="sv") == "En annan inloggningssession pågår redan. Vänta några minuter och försök igen."

  def test_every_code_the_bank_feed_has_a_sentence_for_reaches_an_english_reader_as_that_sentence_never_the_generic_line(self) -> None:
    for code in ("BANK_PROVIDER_REFUSED", "BANK_PROVIDER_UNAVAILABLE"):
      generic = entry(code).message_en
      for provider_code, text in _failure_texts().items():
        body = _provider_refusal(code, provider_code)
        assert get_error_message(body, locale="en") == text["en"], f"{code} {provider_code}"
        assert get_error_message(body, locale="en") != generic, f"{code} {provider_code}"
        assert get_error_message(body, locale="sv") == text["sv"], f"{code} {provider_code}"

  def test_a_code_without_a_sentence_keeps_the_registry_line_in_both_languages(self) -> None:
    body = _provider_refusal("BANK_PROVIDER_REFUSED", "FORMAT_ERROR")
    assert get_error_message(body, locale="en") == entry("BANK_PROVIDER_REFUSED").message_en
    assert get_error_message(body, locale="sv") == entry("BANK_PROVIDER_REFUSED").message_sv
