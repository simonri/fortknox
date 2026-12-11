"""Port of src/lib/errors/__tests__/get-structured-error.test.ts: the agent-facing structured error, its retryable
contract, raise-site remediation, `.single()` with no row and a Zod error that reached the dispatch."""

import re
from typing import Annotated, Any

import anyio
import pytest
from api.common.abort import AbortSignal
from api.common import refusal
from api.common.db_error import db_error
from api.common.error_messages import get_error_message
from api.common.errors import get_structured_error
from api.common.fetch_with_timeout import FetchTimeoutError
from api.common.js_error import error_with
from api.common.refusal import coded_refusal
from api.common.structured_errors import get_error_entry
from api.common.user_facing import user_facing
from api.common.zod import ZNumber, ZodModel, ZodValidationError, ZString, max_len, parse, safe_parse
from api.tests.platform.errors_at_pin import pin_value
from pydantic import ConfigDict

GATEWAY_STUB = "api.auth.gateway_error_page.gateway_error_message"


class TestGetStructuredError:
  @pytest.mark.parametrize(
    ("error", "code"),
    [
      pytest.param(lambda: {"code": "PT409", "message": "BANK_ANCHOR_SETTLEMENT_CHANGED"}, "BANK_ANCHOR_SETTLEMENT_CHANGED", id="raw"),
      pytest.param(lambda: {"error": {"code": "PT409", "message": "BANK_ANCHOR_SETTLEMENT_CHANGED"}}, "BANK_ANCHOR_SETTLEMENT_CHANGED", id="wrapped"),
      pytest.param(
        lambda: __import__("api.bookkeeping.service", fromlist=["x"]).BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_SOURCE_CHANGED", "PT409"),
        "BANK_BOOKING_SOURCE_CHANGED",
        id="bookkeeping",
      ),
    ],
  )
  def test_names_a_bank_refusal_and_requires_refreshed_input_rather_than_an_automatic_retry(self, error: Any, code: str) -> None:
    s = get_structured_error(error())
    assert (s.code, s.retryable) == (code, False)

  def test_keeps_the_generic_conflict_for_an_unregistered_refusal_name(self) -> None:
    s = get_structured_error({"code": "PT409", "message": "SOME_UNREGISTERED_REFUSAL"})
    assert (s.code, s.retryable, s.message_sv) == ("CONFLICT", False, "En konflikt uppstod. Ladda om sidan och försök igen.")

  def test_marks_a_busy_bank_account_lock_as_retryable(self) -> None:
    s = get_structured_error({"code": "PT409", "message": "CASH_ACCOUNT_OPERATION_BUSY"})
    assert (s.code, s.retryable) == ("CASH_ACCOUNT_OPERATION_BUSY", True)

  def test_extracts_code_from_structured_bookkeeping_error(self) -> None:
    result = get_structured_error(
      {"error": {"code": "JOURNAL_ENTRY_NOT_BALANCED", "message": "Debits do not match credits", "details": {"totalDebit": 100, "totalCredit": 90}}}
    )
    assert result.code == "JOURNAL_ENTRY_NOT_BALANCED"
    assert "balanserar inte" in result.message_sv
    assert "Debits" in result.message_en
    assert result.remediation is not None and "Recalculate" in result.remediation["description"]

  def test_extracts_code_from_typed_error_class_with_code_property(self) -> None:
    class FakeBookkeepingError(Exception):
      def __init__(self) -> None:
        super().__init__("Accounts not in chart")
        self.code = "ACCOUNTS_NOT_IN_CHART"
        self.accountNumbers = ["1930", "2641"]

    result = get_structured_error(FakeBookkeepingError())
    assert result.code == "ACCOUNTS_NOT_IN_CHART"
    assert result.remediation is not None and result.remediation["resource"] == "Accounted://chart-of-accounts"

  def test_answers_period_not_locked_with_its_remediation(self) -> None:
    result = get_structured_error(coded_refusal("PERIOD_NOT_LOCKED", "Period must be locked before closing"))
    assert result.code == "PERIOD_NOT_LOCKED"
    assert result.remediation is not None and result.remediation["tool"] == "gnubok_lock_period"

  # close_period / lock_period / run_year_end (MCP) and period-service throw these coded. As plain strings they once
  # fell through to UNKNOWN_ERROR with "Något gick fel" (feedback seq 392722: close_period after run_year_end).
  def test_answers_period_already_closed_with_the_swedish_sentence_and_the_way_on(self) -> None:
    result = get_structured_error(coded_refusal("PERIOD_ALREADY_CLOSED", "Period is already closed"))
    assert result.code == "PERIOD_ALREADY_CLOSED"
    assert result.retryable is False
    assert re.search("redan stängd", result.message_sv)
    assert result.remediation is not None
    assert re.search("gnubok_run_year_end", result.remediation["description"])
    assert result.remediation["tool"] == "gnubok_list_fiscal_periods"

  def test_answers_period_lock_already_locked_with_the_swedish_sentence_and_the_way_on(self) -> None:
    result = get_structured_error(coded_refusal("PERIOD_LOCK_ALREADY_LOCKED", "Period is already locked"))
    assert result.code == "PERIOD_LOCK_ALREADY_LOCKED"
    assert result.retryable is False
    assert result.message_sv == "Perioden är redan låst."
    assert result.remediation is not None
    assert re.search("do not lock first", result.remediation["description"])
    assert result.remediation["tool"] == "gnubok_unlock_period"

  def test_maps_an_over_long_reason_to_validation_error_with_a_specific_swedish_message(self) -> None:
    bad_argument = pin_value(refusal, "bad_argument")
    result = get_structured_error(bad_argument("reason", "reason must be 500 characters or fewer", "Motiveringen får vara högst 500 tecken."))
    assert result.code == "VALIDATION_ERROR"
    assert result.message_sv == "reason: Motiveringen får vara högst 500 tecken."

  def test_answers_a_user_facing_refusal_with_its_code_and_its_own_sentence(self) -> None:
    sentence = "Kan inte låsa period: 3 banktransaktion(er) i perioden saknar bokföring."
    result = get_structured_error(user_facing(Exception(sentence), "PERIOD_HAS_UNBOOKED_TRANSACTIONS"))
    assert result.code == "PERIOD_HAS_UNBOOKED_TRANSACTIONS"
    assert result.message_sv == sentence
    assert result.remediation is not None and result.remediation["tool"] == "gnubok_list_uncategorized_transactions"

  # A sentence is not a code: the throw site says what failed. The inference table these replaced matched words
  # ("already closed") that other refusals also use.
  @pytest.mark.parametrize(
    "sentence",
    [
      "Period must be locked before closing",
      "Period is already closed",
      "Kan inte låsa period: 3 affärstransaktion(er) saknar bokföring.",
      "Transaction already has a journal entry",
      "Invoice not found",
    ],
  )
  def test_reads_no_code_into_the_plain_sentence(self, sentence: str) -> None:
    assert get_structured_error(Exception(sentence)).code == "UNKNOWN_ERROR"

  @pytest.mark.parametrize(
    "sentence",
    [
      'Cannot write to locked/closed fiscal period "2025" (is_closed=t, locked_at=2026-01-31)',
      "Bokföringen är låst t.o.m. 2025-12-31. Kan inte skapa verifikation med datum 2025-11-03.",
    ],
  )
  def test_names_the_database_lock_refusal_period_locked_triggers_raise_it_as_text(self, sentence: str) -> None:
    assert get_structured_error({"code": "P0001", "message": sentence}).code == "PERIOD_LOCKED"
    assert get_structured_error(Exception(f"Database error: {sentence}")).code == "PERIOD_LOCKED"

  def test_produces_insufficient_scope_remediation_with_attempted_scope(self) -> None:
    result = get_structured_error(
      coded_refusal("INSUFFICIENT_SCOPE", 'Insufficient scope: this API key does not have the "bookkeeping:write" scope'),
      attempted_scope="bookkeeping:write",
    )
    assert result.code == "INSUFFICIENT_SCOPE"
    assert result.remediation is not None
    assert '"bookkeeping:write"' in result.remediation["description"]
    assert result.remediation["resource"] == "Accounted://capabilities"

  def test_points_a_key_without_approve_at_the_review_list_in_the_app(self) -> None:
    result = get_structured_error(
      coded_refusal("INSUFFICIENT_SCOPE", 'Insufficient scope: this API key does not have the "pending_operations:approve" scope'),
      attempted_scope="pending_operations:approve",
    )
    assert result.code == "INSUFFICIENT_SCOPE"
    assert result.remediation is not None
    description = result.remediation["description"]
    assert '"pending_operations:approve"' in description
    assert "Att göra > Rutin" in description
    assert "connects again with Godkänn ticked" in description
    # Scopes cannot be added to an existing key, so the generic hint is wrong here.
    assert "add it to the existing key" not in description

  def test_falls_back_to_unknown_error_when_no_code_or_pattern_matches(self) -> None:
    result = get_structured_error(Exception("Something weird happened"))
    assert result.code == "UNKNOWN_ERROR"
    assert result.remediation is None

  def test_handles_plain_string_errors(self) -> None:
    result = get_structured_error("Period must be locked before closing")
    assert result.code == "UNKNOWN_ERROR"
    assert result.message_en == "Period must be locked before closing"

  def test_handles_none_gracefully(self) -> None:
    result = get_structured_error(None)
    assert result.code == "UNKNOWN_ERROR"
    assert result.message_en == "Unknown error"
    assert result.message_sv

  def test_always_returns_swedish_message_even_with_no_match(self) -> None:
    result = get_structured_error(Exception("Random gibberish XYZ"))
    assert len(result.message_sv) > 0


class TestRetryableContract:
  def test_is_explicitly_false_for_a_plain_unclassified_error(self) -> None:
    result = get_structured_error(Exception("nope"))
    assert (result.code, result.retryable) == ("UNKNOWN_ERROR", False)

  def test_classifies_a_wrapped_deadlock_message_as_transient_error(self) -> None:
    # Tools wrap DB errors as plain strings, losing the SQLSTATE: the message pattern survives that wrapping.
    result = get_structured_error(Exception("Database error: deadlock detected"))
    assert (result.code, result.retryable) == ("TRANSIENT_ERROR", True)

  def test_classifies_a_postgres_serialization_failure_sqlstate_as_transient(self) -> None:
    result = get_structured_error(error_with("could not complete", code="40001"))
    assert (result.code, result.retryable) == ("TRANSIENT_ERROR", True)

  def test_classifies_upstream_429_503_statuses_as_transient(self) -> None:
    assert get_structured_error(error_with("slow down", status=429)).retryable is True
    assert get_structured_error(error_with("bad gateway", statusCode=502)).retryable is True

  def test_classifies_fetch_socket_failures_as_transient(self) -> None:
    assert get_structured_error(Exception("fetch failed")).code == "TRANSIENT_ERROR"
    assert get_structured_error(Exception("socket hang up")).retryable is True
    assert get_structured_error(Exception("connect ECONNRESET 1.2.3.4:443")).retryable is True

  # The gateway page a database read meets is cut to its title (auth's lib/supabase/gateway-error-page.ts):
  # Cloudflare's timeouts stay transient.
  @pytest.mark.needs_stub(GATEWAY_STUB)
  def test_classifies_cloudflares_timeout_pages_as_transient_by_the_title_they_keep(self) -> None:
    from api.auth.gateway_error_page import gateway_error_message  # type: ignore[import-not-found]

    for status, title in ((522, "x.supabase.co | 522: Connection timed out"), (524, "x.supabase.co | 524: A timeout occurred")):
      # The body said "timed out" (what the transient patterns matched); the title is what is kept.
      page = f"<html><head><title>{title}</title></head><body>The origin web server timed out responding to this request.</body></html>"
      result = get_structured_error(Exception(f"Database error: {gateway_error_message(status, page)}"))
      assert (result.code, result.retryable) == ("TRANSIENT_ERROR", True)

  # A fetch that outlives AbortSignal.timeout rejects with the platform's own error: a DOMException named
  # TimeoutError, "The operation was aborted due to timeout". No pattern knew it, so twelve Skatteverket calls on
  # 2026-11-05 answered UNKNOWN_ERROR, not retryable.
  @pytest.mark.asyncio
  async def test_classifies_the_platform_timeout_as_transient_and_says_what_to_do(self) -> None:
    signal = AbortSignal.timeout(1)
    await anyio.sleep(0.05)
    timeout = signal.reason
    assert (getattr(timeout, "name", None), str(timeout)) == ("TimeoutError", "The operation was aborted due to timeout")

    result = get_structured_error(timeout)
    assert (result.code, result.retryable) == ("TRANSIENT_ERROR", True)
    assert (
      result.message_en
      == "A service this request depends on did not answer in time. Retry after a short wait; if the request changes something, first check whether it already went through."  # noqa: E501
    )
    assert result.message_sv == "En tjänst som behövs för det här svarade inte i tid. Försök igen om en stund."

  def test_keeps_the_words_of_a_failure_that_wraps_the_platform_timeout(self) -> None:
    result = get_structured_error(Exception("Bank sync failed: The operation was aborted due to timeout"))
    assert (result.code, result.retryable, result.message_en) == ("TRANSIENT_ERROR", True, "Bank sync failed: The operation was aborted due to timeout")

  def test_keeps_the_words_of_a_timeout_its_raiser_worded(self) -> None:
    # Added in the port: Python's TimeoutError and fetch_with_timeout's FetchTimeoutError are not the platform's.
    for worded in (FetchTimeoutError("Skatteverket svarade inte inom 30 s"), TimeoutError("Skatteverket svarade inte inom 30 s")):
      result = get_structured_error(worded)
      assert (result.code, result.retryable, result.message_en) == ("TRANSIENT_ERROR", True, "Skatteverket svarade inte inom 30 s")

  def test_reads_a_timeout_by_its_name_whatever_it_says(self) -> None:
    named = error_with("gave up waiting", name="TimeoutError")
    result = get_structured_error(named)
    assert (result.code, result.retryable, result.message_en) == ("TRANSIENT_ERROR", True, "gave up waiting")

  def test_keeps_a_specific_code_but_still_computes_retryable_from_the_failure(self) -> None:
    # NOT_FOUND is permanent even though nothing in the registry says so explicitly.
    result = get_structured_error(coded_refusal("NOT_FOUND", "Transaction not found"))
    assert (result.code, result.retryable) == ("NOT_FOUND", False)

  def test_lets_an_explicit_registry_retryable_true_win_over_inference(self) -> None:
    assert get_structured_error(error_with("over the cap", code="RATE_LIMITED")).retryable is True


class TestRaiseSiteRemediation:
  def test_lets_a_raised_error_carry_its_own_remediation_over_the_registry_entry(self) -> None:
    err = error_with(
      "Extracted invoice has no usable total",
      code="SI_CREATE_INVALID_INPUT",
      remediation={"description": "Set totals from the underlag, then retry.", "tool": "gnubok_set_inbox_extracted_data", "args": {"inbox_item_id": "inbox-1"}},
    )
    result = get_structured_error(err)
    assert result.code == "SI_CREATE_INVALID_INPUT"
    assert result.remediation == {
      "description": "Set totals from the underlag, then retry.",
      "tool": "gnubok_set_inbox_extracted_data",
      "args": {"inbox_item_id": "inbox-1"},
    }
    assert result.retryable is False

  def test_ignores_a_malformed_raise_site_remediation_and_keeps_the_registry_one(self) -> None:
    err = coded_refusal("PERIOD_NOT_LOCKED", "Period must be locked before closing")
    err.remediation = {"tool": "gnubok_lock_period"}  # type: ignore[attr-defined]  # no description: not a hint
    result = get_structured_error(err)
    assert result.code == "PERIOD_NOT_LOCKED"
    assert result.remediation is not None
    assert result.remediation["tool"] == "gnubok_lock_period"
    assert result.remediation["description"]


class _NoSentence(Exception):
  code = "ASSET_JAMKNING_DATA_REQUIRED"


class _CodeAsSentence(Exception):
  code = "ASSET_ADJUSTMENT_DOCUMENT_REQUIRED"

  def __init__(self) -> None:
    super().__init__("ASSET_ADJUSTMENT_DOCUMENT_REQUIRED")


def _entry(code: str) -> Any:
  found = get_error_entry(code)
  assert found is not None
  return found


class TestATypedErrorThrownWithoutASentence:
  def test_answers_the_registry_text_in_both_languages_when_the_thrown_message_is_empty(self) -> None:
    result = get_structured_error(_NoSentence())
    entry = _entry("ASSET_JAMKNING_DATA_REQUIRED")
    assert (result.code, result.message_sv, result.message_en, result.retryable, result.remediation) == (
      "ASSET_JAMKNING_DATA_REQUIRED",
      entry.message_sv,
      entry.message_en,
      False,
      None,
    )

  def test_answers_the_registry_english_when_the_thrown_message_is_only_the_code(self) -> None:
    result = get_structured_error(_CodeAsSentence())
    entry = _entry("ASSET_ADJUSTMENT_DOCUMENT_REQUIRED")
    assert (result.message_en, result.message_sv) == (entry.message_en, entry.message_sv)

  def test_answers_the_registry_swedish_for_a_plain_object_whose_message_is_only_the_code(self) -> None:
    result = get_structured_error({"code": "ASSET_ADJUSTMENT_DOCUMENT_REQUIRED", "message": "ASSET_ADJUSTMENT_DOCUMENT_REQUIRED"})
    entry = _entry("ASSET_ADJUSTMENT_DOCUMENT_REQUIRED")
    assert (result.message_en, result.message_sv) == (entry.message_en, entry.message_sv)

  def test_keeps_a_sentence_the_thrower_wrote(self) -> None:
    err = error_with("Asset 1224 was sold in March", code="ASSET_ALREADY_DISPOSED")
    assert get_structured_error(err).message_en == "Asset 1224 was sold in March"

  def test_keeps_the_swedish_sentence_built_from_the_details_of_an_envelope_with_an_empty_message(self) -> None:
    envelope = {"error": {"code": "JOURNAL_ENTRY_NOT_BALANCED", "message": "", "details": {"totalDebit": 100, "totalCredit": 90}}}
    assert get_structured_error(envelope).message_sv == get_error_message(envelope)
    assert re.search("100", get_structured_error(envelope).message_sv)


class TestSingleWithNoRow:
  def test_maps_pgrst116_with_0_rows_to_not_found_not_retryable(self) -> None:
    err = db_error({"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object", "details": "The result contains 0 rows"})
    s = get_structured_error(err)
    assert (s.code, s.retryable) == ("NOT_FOUND", False)
    assert "Något gick fel" not in s.message_sv
    assert re.search("no record with that id", s.message_en)

  def test_maps_pgrst116_without_details_to_not_found(self) -> None:
    assert get_structured_error({"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object"}).code == "NOT_FOUND"

  def test_leaves_pgrst116_with_several_rows_alone(self) -> None:
    s = get_structured_error({"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object", "details": "The result contains 2 rows"})
    assert s.code != "NOT_FOUND"


class StrictSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  name: ZString
  steps: list[Annotated[ZString, max_len(5)]]
  days: ZNumber


def zod_error_for(data: Any) -> ZodValidationError:
  parsed = safe_parse(StrictSchema, data)
  assert not parsed.success and parsed.error is not None
  return parsed.error


class TestAZodErrorThatReachedTheDispatch:
  def test_is_validation_error_naming_each_path_never_retryable(self) -> None:
    s = get_structured_error(zod_error_for({"steps": ["too long"], "days": 1}))
    assert (s.code, s.retryable) == ("VALIDATION_ERROR", False)
    assert re.match(r"Invalid arguments: name: .+; steps\.0: ", s.message_en)

  def test_renders_each_reason_in_swedish_telling_a_missing_field_from_a_wrong_type(self) -> None:
    assert get_structured_error(zod_error_for({"steps": [], "days": "x"})).message_sv == "name: Obligatoriskt fält saknas. days: Fel typ: ska vara ett tal."

  def test_treats_a_raised_parse_like_the_returned_error(self) -> None:
    with pytest.raises(ZodValidationError) as raised:
      parse(StrictSchema, {"steps": [], "days": 1})
    s = get_structured_error(raised.value)
    assert (s.code, s.message_sv) == ("VALIDATION_ERROR", "name: Obligatoriskt fält saknas.")

  def test_keeps_internal_error_for_a_parse_of_data_the_server_built_itself(self) -> None:
    s = get_structured_error(
      error_with(
        "The skill body built from these arguments failed its own validation (a server bug): Line 3: use plain Markdown",
        code="INTERNAL_ERROR",
      )
    )
    assert (s.code, s.retryable) == ("INTERNAL_ERROR", False)


class TestRegressionAnErrorNamedZodErrorWithoutIssues:
  def test_falls_through_to_the_generic_path_instead_of_raising(self) -> None:
    # The TS guards with `Array.isArray(error.issues) && error.issues.length > 0`.
    class ZodError(Exception):
      pass

    s = get_structured_error(ZodError("boom"))
    assert s.code != "VALIDATION_ERROR"
    assert s.message_en == "boom"
