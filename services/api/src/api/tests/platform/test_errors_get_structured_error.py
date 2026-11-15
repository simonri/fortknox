"""Port of src/lib/errors/__tests__/get-structured-error.test.ts: the agent-facing structured error, its retryable
contract, raise-site remediation, `.single()` with no row and a Zod error that reached the dispatch."""

import re
from typing import Annotated, Any

import pytest
from api.common.db_error import db_error
from api.common.errors import get_structured_error
from api.common.js_error import error_with
from api.common.zod import ZNumber, ZodModel, ZodValidationError, ZString, max_len, parse, safe_parse
from pydantic import ConfigDict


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
        marks=pytest.mark.needs_stub("api.bookkeeping.service.BookkeepingDatabaseError"),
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

  def test_infers_period_not_locked_from_message_text(self) -> None:
    result = get_structured_error(Exception("Period must be locked before closing"))
    assert result.code == "PERIOD_NOT_LOCKED"
    assert result.remediation is not None and result.remediation["tool"] == "gnubok_lock_period"

  def test_infers_period_already_closed_from_the_plain_throw(self) -> None:
    result = get_structured_error(Exception("Period is already closed"))
    assert result.code == "PERIOD_ALREADY_CLOSED"
    assert result.retryable is False
    assert re.search("redan stängd", result.message_sv)
    assert result.remediation is not None
    assert re.search("gnubok_run_year_end", result.remediation["description"])
    assert result.remediation["tool"] == "gnubok_list_fiscal_periods"

  def test_infers_period_lock_already_locked_from_the_plain_throw(self) -> None:
    result = get_structured_error(Exception("Period is already locked"))
    assert result.code == "PERIOD_LOCK_ALREADY_LOCKED"
    assert result.retryable is False
    assert result.message_sv == "Perioden är redan låst."
    assert result.remediation is not None
    assert re.search("do not lock first", result.remediation["description"])
    assert result.remediation["tool"] == "gnubok_unlock_period"

  def test_maps_an_over_long_reason_to_validation_error_with_a_specific_swedish_message(self) -> None:
    result = get_structured_error(Exception("reason must be 500 characters or fewer"))
    assert result.code == "VALIDATION_ERROR"
    assert result.message_sv == "Motiveringen får vara högst 500 tecken."

  def test_infers_period_has_unbooked_transactions_from_swedish_lock_error_message(self) -> None:
    result = get_structured_error(Exception("Kan inte låsa period: 3 affärstransaktion(er) saknar bokföring."))
    assert result.code == "PERIOD_HAS_UNBOOKED_TRANSACTIONS"
    assert result.remediation is not None and result.remediation["tool"] == "gnubok_list_uncategorized_transactions"

  def test_produces_insufficient_scope_remediation_with_attempted_scope(self) -> None:
    result = get_structured_error(
      Exception('Insufficient scope: this API key does not have the "bookkeeping:write" scope'), attempted_scope="bookkeeping:write"
    )
    assert result.code == "INSUFFICIENT_SCOPE"
    assert result.remediation is not None
    assert '"bookkeeping:write"' in result.remediation["description"]
    assert result.remediation["resource"] == "Accounted://capabilities"

  def test_points_a_key_without_approve_at_the_review_list_in_the_app(self) -> None:
    result = get_structured_error(
      Exception('Insufficient scope: this API key does not have the "pending_operations:approve" scope'), attempted_scope="pending_operations:approve"
    )
    assert result.code == "INSUFFICIENT_SCOPE"
    assert result.remediation is not None
    description = result.remediation["description"]
    assert '"pending_operations:approve"' in description
    assert "Att göra > Agentförslag" in description
    assert "connects again with Godkänn ticked" in description
    # Scopes cannot be added to an existing key, so the generic hint is wrong here.
    assert "add it to the existing key" not in description

  def test_infers_transaction_already_categorized(self) -> None:
    result = get_structured_error(Exception("Transaction already has a journal entry"))
    assert result.code == "TRANSACTION_ALREADY_CATEGORIZED"
    assert result.remediation is not None and result.remediation["tool"] == "gnubok_uncategorize_transaction"

  def test_falls_back_to_unknown_error_when_no_code_or_pattern_matches(self) -> None:
    result = get_structured_error(Exception("Something weird happened"))
    assert result.code == "UNKNOWN_ERROR"
    assert result.remediation is None

  def test_handles_plain_string_errors(self) -> None:
    result = get_structured_error("Period must be locked before closing")
    assert result.code == "PERIOD_NOT_LOCKED"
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

  def test_keeps_a_specific_inferred_code_but_still_computes_retryable_from_the_failure(self) -> None:
    result = get_structured_error(Exception("Transaction not found"))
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
    err = error_with("Period must be locked before closing", remediation={"tool": "gnubok_lock_period"})
    result = get_structured_error(err)
    assert result.code == "PERIOD_NOT_LOCKED"
    assert result.remediation is not None
    assert result.remediation["tool"] == "gnubok_lock_period"
    assert result.remediation["description"]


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
