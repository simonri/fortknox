"""Port of src/lib/errors/__tests__/database-error-floor.test.ts: a database error envelope is not an app error
envelope (issue #2831).

The driver returns `{code, message, details, hint}`, the same shape as the app's own `{code, message}`. For the codes
whose message Postgres writes itself (classes 22, 23, 42 and PostgREST's PGRST codes) the Swedish sentence for the
code is the floor. What the SQL functions write for the reader still gets through: Swedish sentences, registered codes
and every message under P0001.
"""

import re
from typing import Any

import pytest
from api.common.error_messages import get_error_message
from api.common.errors import get_structured_error
from api.common.structured_errors import get_error_entry
from api.tests.platform.errors_at_pin import at_pin, errors_at_pin

PERMISSION_AT_PIN = errors_at_pin("the pin's 42501 sentence")


def pg(code: str, message: str, details: str | None = None) -> dict[str, Any]:
  """A database error exactly as the driver hands it back."""
  return {"code": code, "message": message, "details": details, "hint": None}


UNMAPPED_FK = pg(
  "23503",
  'update or delete on table "customers" violates foreign key constraint "recurring_invoice_schedules_customer_id_fkey" on table "recurring_invoice_schedules"',
  'Key (id)=(8c1b8f1e-6a8e-4b8a-9f57-3f1f0c2d9e11) is still referenced from table "recurring_invoice_schedules".',
)
UNIQUE = pg("23505", 'duplicate key value violates unique constraint "bankid_consumed_sessions_pkey"', "Key (session_id)=(abc) already exists.")

# Any sign of the database's own text in what the user is shown.
RAW = re.compile(r'violates|constraint|_fkey|_pkey|duplicate key|relation|column|table "|PGRST|invalid input|permission denied|row-level', re.I)


def entry(code: str) -> Any:
  found = get_error_entry(code)
  assert found is not None
  return found


class TestTheSwedishFloorForDatabaseAuthoredCodes:
  def test_an_unmapped_23503_gets_the_generic_foreign_key_sentence(self) -> None:
    msg = get_error_message(UNMAPPED_FK, context="customer", status_code=500)
    assert msg == "Posten kan inte ändras eftersom den refereras av annan data."
    assert not RAW.search(msg)
    assert "8c1b8f1e" not in msg

  def test_an_unmapped_23505_gets_the_generic_duplicate_sentence(self) -> None:
    # "session" is on the keyword list is_swedish_user_message lets through: the floor must not use it on database text.
    msg = get_error_message(UNIQUE)
    assert msg == "En post med samma uppgifter finns redan."
    assert not RAW.search(msg)

  @pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
      ("23514", 'new row for relation "invoices" violates check constraint "invoices_document_type_check"', "Värdet uppfyller inte de tillåtna kraven."),
      ("23502", 'null value in column "company_id" of relation "invoices" violates not-null constraint', "Ett obligatoriskt fält saknas."),
      ("22P02", 'invalid input syntax for type uuid: "Företag AB"', "Ogiltigt värde angavs."),
      ("22003", "numeric field overflow", "Värdet är utanför tillåtet intervall."),
      pytest.param(
        "42501",
        'new row violates row-level security policy for table "invoices"',
        "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet.",
        marks=PERMISSION_AT_PIN,
      ),
      pytest.param(
        "42501",
        "permission denied for table invoices",
        "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet.",
        marks=PERMISSION_AT_PIN,
      ),
    ],
  )
  def test_code_message(self, code: str, message: str, expected: str) -> None:
    msg = get_error_message(pg(code, message))
    assert msg == expected
    assert not RAW.search(msg)

  def test_a_quoted_value_with_aao_does_not_make_the_database_text_pass_as_swedish(self) -> None:
    assert get_error_message(pg("22P02", 'invalid input syntax for type integer: "två"')) == "Ogiltigt värde angavs."

  @at_pin("the pin's 400 and generic floor sentences")
  def test_a_code_without_its_own_sentence_falls_back_to_status_then_context_then_generic(self) -> None:
    too_long = pg("22001", "value too long for type character varying(50)")
    assert get_error_message(too_long, status_code=400) == "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
    assert get_error_message(too_long, context="supplier") == "Kunde inte hantera leverantören. Försök igen."
    assert get_error_message(too_long) == "Något gick fel. Försök igen, och kontakta support om det fortsätter."

  def test_a_schema_error_and_a_postgrest_error_never_show_their_text(self) -> None:
    assert not RAW.search(get_error_message(pg("42703", "column invoices.session_ref does not exist")))
    pgrst = get_error_message(pg("PGRST202", "Could not find the function public.delete_last_voucher(p_id) in the schema cache"), context="journal_entry")
    assert pgrst == "Kunde inte hantera verifikationen. Försök igen."

  def test_english_locale_gets_the_english_floor(self) -> None:
    assert get_error_message(UNMAPPED_FK, locale="en") == "This record cannot be changed because other data refers to it."
    assert get_error_message(UNIQUE, locale="en") == "A record with the same details already exists."

  def test_the_same_envelope_forwarded_inside_error_is_floored_too(self) -> None:
    assert get_error_message({"error": UNMAPPED_FK}) == "Posten kan inte ändras eftersom den refereras av annan data."

  @at_pin("the pin's 42501 sentence")
  def test_english_prose_raised_under_42501_around_a_swedish_name_is_floored(self) -> None:
    assert (
      get_error_message(pg("42501", "Only byrå team owners and admins can create client companies"))
      == "Du har inte behörighet att göra det här i företaget. Be en ägare eller administratör om behörighet."
    )

  def test_reaches_the_agent_facing_message_sv_too_while_message_en_keeps_the_raw_text(self) -> None:
    structured = get_structured_error(UNIQUE)
    assert structured.message_sv == "En post med samma uppgifter finns redan."
    assert structured.message_en == UNIQUE["message"]


class TestWhatTheSqlFunctionsWriteForTheReaderStillGetsThrough:
  def test_a_registered_code_raised_under_23514_answers_with_its_registry_sentence_in_both_locales(self) -> None:
    # make_cash_account_primary: RAISE ... USING ERRCODE = '23514'.
    err = pg("23514", "CASH_ACCOUNT_PRIMARY_INELIGIBLE: not_sek")
    assert get_error_message(err) == entry("CASH_ACCOUNT_PRIMARY_INELIGIBLE").message_sv
    assert get_error_message(err, locale="en") == entry("CASH_ACCOUNT_PRIMARY_INELIGIBLE").message_en

  @at_pin("the fiscal-year date guards' codes under 23514")
  def test_the_fiscal_year_date_guards_answer_with_their_registry_sentences(self) -> None:
    # enforce_entry_date_in_fiscal_period and guard_fiscal_period_redate_entries (migration 20261024140200) raise under
    # 23514.
    entry_date = pg(
      "23514",
      "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD: verifikationsdatumet 2025-12-31 ligger utanför räkenskapsåret 2026 (2026-01-01 till 2026-12-31)",
    )
    assert get_error_message(entry_date) == entry("ENTRY_DATE_OUTSIDE_FISCAL_PERIOD").message_sv
    redate = pg("23514", "FISCAL_PERIOD_DATES_BLOCKED: 2 verifikationer skulle hamna utanför räkenskapsåret 2026-02-01 till 2026-12-31")
    assert get_error_message(redate) == entry("FISCAL_PERIOD_DATES_BLOCKED").message_sv

  def test_a_registered_code_raised_as_p0001_answers_with_its_registry_sentence(self) -> None:
    err = pg("P0001", "INVOICE_QUOTE_ALREADY_INVOICED: quote 1 has a live converted invoice")
    assert get_error_message(err) == entry("INVOICE_QUOTE_ALREADY_INVOICED").message_sv

  def test_a_swedish_sentence_raised_under_a_database_authored_code_passes_through(self) -> None:
    sentence = "Ingående saldon är låsta: den anställda har en bokförd lönekörning."
    assert get_error_message(pg("23514", sentence)) == sentence
    assert get_error_message(pg("42501", 'Endast ägare kan ändra detta för "Företaget AB".')) == 'Endast ägare kan ändra detta för "Företaget AB".'

  def test_a_swedish_p0001_sentence_passes_through_unchanged(self) -> None:
    sentence = "Verifikatet kan inte raderas: utlägget är redan utbetalt eller ligger i en utbetalning. Ångra utbetalningen först."
    assert get_error_message(pg("P0001", sentence), context="journal_entry", status_code=400) == sentence

  def test_an_english_p0001_message_with_no_translation_passes_through_as_before(self) -> None:
    message = "Payment batch is not in an exportable state"
    assert get_error_message(pg("P0001", message), context="journal_entry", status_code=400) == message

  def test_the_live_delete_last_voucher_status_refusal_gets_its_swedish_sentence(self) -> None:
    message = "Only posted or draft entries can be deleted (current status: cancelled)"
    assert get_error_message(pg("P0001", message), context="journal_entry", status_code=400) == "Endast bokförda verifikationer och utkast kan raderas."

  def test_an_unregistered_code_raised_as_p0001_passes_through_as_before(self) -> None:
    assert get_error_message(pg("P0001", "SOME_UNREGISTERED_REFUSAL: detail")) == "SOME_UNREGISTERED_REFUSAL: detail"

  def test_delete_last_voucher_refusals_raised_as_p0001_get_the_swedish_sentences_written_for_them(self) -> None:
    route: dict[str, Any] = {"context": "journal_entry", "status_code": 400}
    assert get_error_message(pg("P0001", "Cannot delete voucher in a locked fiscal period"), **route) == "Verifikationen kan inte raderas: perioden är låst."
    assert (
      get_error_message(pg("P0001", "Only company owners and admins can delete vouchers"), **route)
      == "Endast ägare och administratörer kan radera verifikationer."
    )
    assert (
      get_error_message(pg("P0001", "Cannot delete: other entries reference this voucher (1 references)"), **route)
      == "Verifikationen kan inte raderas eftersom andra verifikationer (t.ex. storno eller rättelse) refererar till den."
    )

  def test_a_registered_pt409_name_still_answers_with_its_own_sentence(self) -> None:
    assert get_error_message(pg("PT409", "BANK_BOOKING_SOURCE_CHANGED")) == entry("BANK_BOOKING_SOURCE_CHANGED").message_sv


class TestAppEnvelopesAreNotDatabaseEnvelopes:
  def test_a_registry_code_with_a_swedish_message_passes_through_unchanged(self) -> None:
    assert (
      get_error_message({"code": "CUSTOMER_HAS_INVOICES", "message": "Kunden har fakturor och kan inte tas bort."})
      == "Kunden har fakturor och kan inte tas bort."
    )

  def test_an_app_envelope_in_english_locale_still_prefers_message_en(self) -> None:
    assert get_error_message({"code": "SOME_CODE", "message": "Kunde inte spara.", "message_en": "Could not save."}, locale="en") == "Could not save."

  def test_the_canonical_error_envelope_keeps_its_registry_handling(self) -> None:
    assert get_error_message({"error": {"code": "FISCAL_PERIOD_NOT_FOUND", "message": "..."}}) == "Räkenskapsperioden kunde inte hittas."

  def test_an_all_letter_five_character_code_is_not_read_as_a_sqlstate(self) -> None:
    assert get_error_message({"code": "BUTIK", "message": "Arbetet kan inte väljas här."}) == "Arbetet kan inte väljas här."
