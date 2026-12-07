"""Ports of src/lib/errors/__tests__/user-facing.test.ts, signoff-codes.test.ts and validation-details.test.ts: errors
whose own message is written for the reader, the reconciliation sign-off codes, and the canonical validation details
in the UI."""

import json
from typing import Any

import pytest
import structlog
from api.common.api_schemas.sie import SIEJobMappingsSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response
from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE
from api.common.js_error import error_with, own_props
from api.common.structured_errors import get_error_entry
from api.common.user_facing import user_facing, user_facing_code
from api.common.zod import safe_parse
from api.tests.platform.errors_at_pin import at_pin

LOG = structlog.get_logger()


def envelope_of(err: Any, **ctx: Any) -> tuple[int, dict[str, Any]]:
  res = error_response(err, LOG, request_id="req-1", **ctx)
  return res.status_code, json.loads(res.body)


# ── user-facing.test.ts ─────────────────────────────────────────────────────────────────────────────────────


class TestUserFacing:
  def test_keeps_the_sentence_the_author_wrote_instead_of_the_registry_line(self) -> None:
    # A klarmarkerat fiscal year reached the wizard as a 500, on a state the user can undo in two clicks.
    refusal = "Räkenskapsåret 2021 är markerat som avslutat i ett tidigare program. Öppna det igen under Inställningar > Bokföring > Räkenskapsår."
    status, body = envelope_of(user_facing(Exception(refusal)))
    assert body["error"]["message"] == refusal
    assert status == 400

  def test_stays_swedish_in_both_locales(self) -> None:
    _, body = envelope_of(user_facing(Exception("Välj vad som ska importeras.")))
    assert body["error"]["message"] == "Välj vad som ska importeras."
    assert body["error"]["message_en"] == "Välj vad som ska importeras."

  def test_survives_a_validation_error_that_also_carries_field_issues(self) -> None:
    refusal = "Perioden är låst. Öppna den under Bokföring > Perioder."
    _, body = envelope_of(
      user_facing(Exception(refusal), "VALIDATION_ERROR"),
      details={"issues": [{"field": "entry_date", "message": "Ogiltigt datum", "code": "invalid"}]},
    )
    assert body["error"]["message"] == refusal
    assert body["error"]["message_en"] == refusal
    # The issues themselves are untouched: API clients still get the array.
    assert len(body["error"]["details"]["issues"]) == 1

  def test_still_summarises_field_issues_when_no_sentence_was_authored(self) -> None:
    _, body = envelope_of(
      error_with("nope", code="VALIDATION_ERROR"),
      details={"issues": [{"field": "entry_date", "message": "Ogiltigt datum", "code": "invalid"}]},
    )
    assert body["error"]["message"] != "nope"
    assert "entry_date" in body["error"]["message"]

  def test_lets_the_caller_pick_how_the_failure_is_classified(self) -> None:
    _, body = envelope_of(user_facing(Exception("Importen är pausad."), "CONFLICT"))
    assert body["error"]["code"] == "CONFLICT"
    assert body["error"]["message"] == "Importen är pausad."

  def test_falls_back_rather_than_inventing_a_code_the_registry_does_not_know(self) -> None:
    status, body = envelope_of(user_facing(Exception("Hittepå."), "NOT_A_REAL_CODE"))
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert status == 500

  @at_pin("a refused connection is TRANSIENT_ERROR")
  def test_leaves_an_unmarked_error_alone_so_nothing_leaks_by_default(self) -> None:
    status, body = envelope_of(Exception("connect ECONNREFUSED 127.0.0.1:5432"))
    assert "ECONNREFUSED" not in body["error"]["message"]
    # A refused connection is transient: the same request may succeed later.
    assert status == 503
    assert body["error"]["code"] == "TRANSIENT_ERROR"

  def test_keeps_an_unidentified_failure_the_500_it_always_was(self) -> None:
    status, body = envelope_of(Exception("Cannot read properties of undefined"))
    assert "undefined" not in body["error"]["message"]
    assert status == 500
    assert body["error"]["code"] == "INTERNAL_ERROR"

  def test_refuses_an_empty_sentence_which_is_worse_than_the_canned_one(self) -> None:
    _, body = envelope_of(user_facing(Exception("   ")))
    assert body["error"]["message"].strip() != ""

  def test_does_not_expose_the_marker_to_anything_that_enumerates_the_error(self) -> None:
    err = user_facing(Exception("x"))
    assert own_props(err) == {}
    assert json.dumps(own_props(err)) == "{}"
    assert user_facing_code(err) == "VALIDATION_ERROR"
    assert user_facing_code(Exception("x")) is None


# ── signoff-codes.test.ts ───────────────────────────────────────────────────────────────────────────────────

CODES = [
  "INVALID_DATE",
  "DATE_IN_FUTURE",
  "NOT_FETCHED_THROUGH",
  "OUTSIDE_UNKNOWN",
  "NOT_RECONCILED",
  "NOTE_REQUIRED",
  "ALREADY_SIGNED_OFF",
  "SIGNOFF_NOT_FOUND",
  "ALREADY_REOPENED",
  "SIGNOFF_RACE",
  "EXTERNAL_BALANCE_NOT_ALLOWED",
]


def signoff_error(message: str, code: str, details: Any = None) -> Exception:
  """ReconciliationSignoffError (lib/reconciliation/signoff.ts) is an Error with own `name`, `code` and `details`;
  reconciliation is not ported yet, so the same shape stands in for it here."""
  return error_with(message, name="ReconciliationSignoffError", code=code, details=details)


class TestReconciliationSignoffCodes:
  def test_registers_every_code_with_a_swedish_and_an_english_message(self) -> None:
    for code in CODES:
      entry = get_error_entry(code)
      assert entry is not None, code
      assert entry.message_sv.strip(), code
      assert entry.message_en.strip(), code
      assert entry.thrown_message_sv is True, code

  def test_passes_the_thrown_swedish_text_through_verbatim_runtime_detail_included(self) -> None:
    err = signoff_error("Skattekontot är hämtat t.o.m. 2026-08-20. Hämta igen innan du stämmer av ett senare datum.", "NOT_FETCHED_THROUGH")
    assert get_error_message(err) == "Skattekontot är hämtat t.o.m. 2026-08-20. Hämta igen innan du stämmer av ett senare datum."
    refused = signoff_error(
      "Kontot har en oförklarad differens. Koppla eller bokför raderna först, eller signera med en notering.",
      "NOT_RECONCILED",
      {"unexplained_difference": 53717},
    )
    assert get_error_message(refused) == "Kontot har en oförklarad differens. Koppla eller bokför raderna först, eller signera med en notering."
    assert "Något gick fel" not in get_error_message(refused)

  def test_gives_english_users_the_registry_text(self) -> None:
    err = signoff_error("Kontot har en oförklarad differens.", "NOT_RECONCILED")
    entry = get_error_entry("NOT_RECONCILED")
    assert entry is not None
    assert get_error_message(err, locale="en") == entry.message_en


# ── validation-details.test.ts ──────────────────────────────────────────────────────────────────────────────


def validation_envelope(issues: Any) -> dict[str, Any]:
  return {"error": {"code": "VALIDATION_ERROR", "message": "Förfrågan innehåller ogiltiga uppgifter.", "details": {"issues": issues}}}


class TestCanonicalValidationDetailsInTheUi:
  @pytest.mark.parametrize("locale", ["sv", "en"])
  def test_shows_the_actual_rejected_source_account(self, locale: Any) -> None:
    message = get_error_message(
      validation_envelope([{"field": "0.targetAccount", "message": ACCOUNT_NUMBER_MESSAGE, "sourceAccount": "193000"}]), locale=locale
    )
    assert "193000" in message
    assert ("fyra siffror" if locale == "sv" else "four digits") in message
    assert "ogiltiga uppgifter" not in message

  def test_renders_the_real_json_response_without_corrupting_swedish_characters(self) -> None:
    checked = safe_parse(
      SIEJobMappingsSchema,
      [{"sourceAccount": "999", "targetAccount": "999", "sourceName": "Källkonto", "targetName": "Målkonto", "confidence": 1, "matchType": "manual"}],
    )
    assert checked.success is False
    response = error_response(checked.error, LOG, request_id="test-request")
    body = json.loads(response.body.decode("utf-8"))
    assert body["error"]["details"]["issues"][0]["message"] == "Kontonummer måste vara 4 siffror"
    assert "Målkontot måste ha exakt fyra siffror" in get_error_message(body)

  def test_shows_all_three_useful_issues_and_summarizes_the_remaining_count(self) -> None:
    message = get_error_message(validation_envelope([{"field": f"rows.{i}.name", "message": "Namnet saknas."} for i in range(5)]))
    assert "rows.0.name" in message
    assert "rows.2.name" in message
    assert "rows.3.name" not in message
    assert "(+2 till)" in message

  @pytest.mark.parametrize("issues", [None, [], [None, {}, {"message": 42}], [{"message": "TypeError at secret.ts:12"}]])
  def test_falls_back_safely_for_malformed_or_technical_details(self, issues: Any) -> None:
    assert get_error_message(validation_envelope(issues)) == "Förfrågan innehåller ogiltiga uppgifter."
