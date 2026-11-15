# ruff: noqa: E501 (expected messages are kept on one line, verbatim from the TS)
"""Port of src/lib/errors/__tests__/get-error-message.test.ts.

The typed bookkeeping errors (lib/bookkeeping/errors.ts) and the invoice payment-account helpers
(lib/invoices/payment-accounts.ts) are other modules' to port: the cases that need them wait for those stubs
(needs_stub)."""

import re
from typing import Any

import pytest
from api.common.error_messages import get_error_message, get_provider_resource_forbidden_message, is_swedish_user_message, looks_like_user_facing_swedish
from api.common.js_error import error_with
from api.common.structured_errors import get_error_entry, list_error_codes

needs_bookkeeping = pytest.mark.needs_stub("api.bookkeeping.service.JournalEntryNotBalancedError")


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
  @needs_bookkeeping
  def test_journal_entry_not_balanced_error_instance_rich_swedish_amount_message(self) -> None:
    from api.bookkeeping.service import JournalEntryNotBalancedError

    msg = get_error_message(JournalEntryNotBalancedError(100, 80), context="transaction")
    assert "balanserar inte" in msg
    assert re.search("100", msg) and re.search("80", msg)
    assert "Journal entry is not balanced" not in msg

  @pytest.mark.needs_stub("api.bookkeeping.service.BookkeepingDatabaseError")
  def test_bookkeeping_database_error_instance_swedish_never_the_raw_constraint_string(self) -> None:
    from api.bookkeeping.service import BookkeepingDatabaseError

    msg = get_error_message(
      BookkeepingDatabaseError("commit_entry", 'new row for relation "journal_entries" violates check constraint "check_balanced"'), context="transaction"
    )
    assert msg == "Verifikationen kunde inte sparas. Försök igen."
    assert "check constraint" not in msg
    assert "Database operation" not in msg

  @pytest.mark.needs_stub("api.bookkeeping.service.BookkeepingDatabaseError")
  def test_bookkeeping_database_error_instance_wrapping_a_period_lock_trigger(self) -> None:
    from api.bookkeeping.service import BookkeepingDatabaseError

    msg = get_error_message(BookkeepingDatabaseError("commit_entry", "Cannot create entry in locked/closed fiscal period"))
    assert msg == "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."

  @pytest.mark.needs_stub("api.bookkeeping.service.AccountsNotInChartError")
  def test_accounts_not_in_chart_error_instance_swedish_account_activation_message(self) -> None:
    from api.bookkeeping.service import AccountsNotInChartError

    assert get_error_message(AccountsNotInChartError(["1930"])) == "Följande konton behöver aktiveras: 1930"

  @pytest.mark.needs_stub("api.bookkeeping.service.CannotReverseStornoError")
  def test_cannot_reverse_storno_error_instance_registry_swedish_message(self) -> None:
    from api.bookkeeping.service import CannotReverseStornoError

    msg = get_error_message(CannotReverseStornoError("storno"))
    assert msg == "En stornering kan inte stornas. Om verifikationen makulerades av misstag, bokför den på nytt (kopiera originalet)."
    assert "Cannot reverse" not in msg

  @pytest.mark.needs_stub("api.bookkeeping.service.CannotReverseStornoError")
  def test_locale_en_on_a_typed_instance_registry_english_message(self) -> None:
    from api.bookkeeping.service import CannotReverseStornoError

    msg = get_error_message(CannotReverseStornoError("storno"), locale="en")
    assert msg == "A storno entry cannot be reversed. If the entry was cancelled by mistake, re-book it (copy the original)."

  def test_regression_plain_object_bare_envelope_with_a_swedish_message_passes_through_unchanged(self) -> None:
    msg = get_error_message({"code": "SOME_CODE", "message": "Kunde inte hantera fakturan. Försök igen."})
    assert msg == "Kunde inte hantera fakturan. Försök igen."


class TestUnknownCodeErrorInstancesNeverLeakRawText:
  @pytest.mark.needs_stub("api.bookkeeping.service.CannotEditNonDraftError")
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
        "details": ["Tomas Tysén: Bankuppgifter saknas (clearingnummer och/eller kontonummer)"],
        "warnings": [],
      },
      context="salary",
      status_code=400,
    )
    assert "Tomas Tysén" in msg
    assert "Bankuppgifter saknas" in msg
    assert "Valideringsfel" in msg
    assert msg != "Förfrågan innehåller ogiltiga uppgifter."

  def test_joins_multiple_items_and_caps_the_list_with_an_overflow_hint(self) -> None:
    details = [f"Anställd {i + 1}: Bankuppgifter saknas" for i in range(7)]
    msg = get_error_message({"error": "Valideringsfel", "details": details}, status_code=400)
    assert "Anställd 1" in msg
    assert "Anställd 5" in msg
    assert "•" in msg
    assert "(+2 till)" in msg
    assert "Anställd 6" not in msg

  def test_ignores_a_non_string_details_array_and_falls_through_to_the_status_fallback(self) -> None:
    assert get_error_message({"error": "oklart fel", "details": [{"x": 1}]}, status_code=400) == "Förfrågan innehåller ogiltiga uppgifter."


class TestPaymentFileRouteMessagesSurface:
  def test_surfaces_a_saknar_bankkontouppgifter_message_instead_of_the_generic_400(self) -> None:
    msg = get_error_message({"error": "2 anställd(a) saknar bankkontouppgifter"}, context="salary", status_code=400)
    assert msg == "2 anställd(a) saknar bankkontouppgifter"

  def test_surfaces_a_kravs_message_instead_of_the_generic_400(self) -> None:
    msg = get_error_message({"error": "Momsregistreringsnummer krävs när företaget är momsregistrerat (ML 17 kap. 24 §)"}, context="settings", status_code=400)
    assert "krävs" in msg
    assert msg != "Förfrågan innehåller ogiltiga uppgifter."

  def test_surfaces_the_missing_company_bank_account_message(self) -> None:
    msg = get_error_message(
      {
        "error": "Företagets bankkonto (clearingnummer och kontonummer) saknas i företagsinställningar. Fyll i det under Inställningar → Fakturering för att skapa betalfil."
      },
      context="salary",
      status_code=400,
    )
    assert "Företagets bankkonto" in msg
    assert msg != "Förfrågan innehåller ogiltiga uppgifter."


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

  def test_falls_through_to_http_status_map(self) -> None:
    assert get_error_message(None, status_code=404) == "Resursen kunde inte hittas."

  def test_falls_through_to_generic_message(self) -> None:
    assert get_error_message(None) == "Något gick fel. Försök igen."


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
    assert msg != "Något gick fel. Försök igen."

  def test_the_inner_error_object_alone_also_resolves(self) -> None:
    msg = get_error_message(ENVELOPE["error"], status_code=409)
    assert "låst" in msg
    assert msg != "Något gick fel. Försök igen."

  def test_a_payload_too_large_rejection_says_so_with_no_body_to_read(self) -> None:
    assert get_error_message(None, status_code=413) == "Filen är för stor för att skickas. Försök igen med en mindre fil."
    assert get_error_message(None, status_code=413, locale="en") == "The file is too large to send. Try again with a smaller file."

  def test_an_error_of_body_error_stringifies_the_envelope_to_object_object(self) -> None:
    # The defect in one line: JS's Error constructor calls String() on the object.
    from api.common.js_error import js_str

    assert js_str(ENVELOPE["error"]) == "[object Object]"

  def test_an_error_of_body_error_discards_the_reason_and_yields_the_generic_fallback(self) -> None:
    assert get_error_message(Exception("[object Object]")) == "Något gick fel. Försök igen."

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

  def test_the_same_call_handles_an_unparseable_body_via_status_code(self) -> None:
    assert get_error_message(None, status_code=403) == "Du har inte behörighet att utföra denna åtgärd."

  def test_english_locale_gets_message_en_from_the_envelope_not_the_swedish_prose(self) -> None:
    msg = get_error_message(ENVELOPE, status_code=409, locale="en")
    assert "Räkenskapsperioden" not in msg
    assert msg != "Something went wrong. Please try again."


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
    assert msg != "Något gick fel. Försök igen."

  def test_an_english_body_still_falls_to_the_status_map_not_passthrough(self) -> None:
    assert get_error_message({"error": "Extension context required"}, status_code=500) == "Ett oväntat serverfel uppstod. Försök igen senare."

  def test_the_0_verifikationer_import_guard_sentence_passes_through_verbatim(self) -> None:
    thrown = Exception(
      "Importen skapade 0 verifikationer: markerar som misslyckad så filen kan importeras om utan replace/undo. Granska varningarna för att se vilka konton som behöver mappas."
    )
    msg = get_error_message(thrown)
    assert "0 verifikationer" in msg
    assert msg != "Något gick fel. Försök igen."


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


needs_payment_accounts = pytest.mark.needs_stub("api.invoices.service.is_invoice_payment_account_currency")


class TestInvoiceSendPaymentAccountMissing:
  @needs_payment_accounts
  def test_sek_invoice_names_bankgiro_plusgiro_swish_not_a_currency_account(self) -> None:
    msg = get_error_message(payment_envelope("SEK"), status_code=400)
    assert "bankgiro" in msg
    assert "Inställningar → Fakturering" in msg
    assert not re.search("valuta", msg, re.I)

  @needs_payment_accounts
  def test_eur_invoice_asks_for_an_iban_account_for_eur(self) -> None:
    msg = get_error_message(payment_envelope("EUR"), status_code=400)
    assert "EUR" in msg
    assert "IBAN" in msg

  @needs_payment_accounts
  def test_english_locale_gets_the_currency_specific_english_text(self) -> None:
    msg = get_error_message(payment_envelope("SEK"), status_code=400, locale="en")
    assert "bankgiro" in msg
    assert "Settings → Invoicing" in msg
    assert not re.search("currency", msg, re.I)

  def test_without_a_currency_in_details_falls_back_to_the_registry_text(self) -> None:
    # The original case's first half: no currency in details never reaches the invoicing stub.
    assert get_error_message(payment_envelope(), status_code=400) == entry("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING").message_sv

  @needs_payment_accounts
  def test_without_a_currency_in_details_falls_back_to_the_registry_text_unknown_currency(self) -> None:
    # The same case's second half: a currency with no payment account kind is asked of the invoicing stub.
    assert get_error_message(payment_envelope("JPY"), status_code=400) == entry("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING").message_sv

  @needs_payment_accounts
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

  def test_still_hides_english_and_technical_text_behind_the_status_context_fallback(self) -> None:
    server_error = "Ett oväntat serverfel uppstod. Försök igen senare."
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

  @pytest.mark.needs_stub("api.bookkeeping.service.BookkeepingDatabaseError")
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
