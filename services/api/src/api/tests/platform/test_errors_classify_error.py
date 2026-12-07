"""Port of src/lib/errors/__tests__/classify-error.test.ts.

One classification behind every door. REST (error_response, and v1 through it) and MCP (get_structured_error) used to
decide the code each on their own, and the same failure answered differently. At the pin both take classify_error's
code; they differ only in wording and in the name of the fallback. classify_error and bad_argument arrive with
get-structured-error.ts and refusal.ts at the pin (platform.delta.05): every case waits for them.
"""

import json
from typing import Any

import pytest
import structlog
from api.bookkeeping.service import JournalEntryNotFoundError
from api.common import errors, refusal
from api.common.errors import error_response, get_structured_error
from api.common.js_error import error_with
from api.common.refusal import coded_refusal
from api.common.user_facing import user_facing
from api.common.zod import ZNumber, ZodModel, safe_parse
from api.tests.platform.errors_at_pin import at_pin, pin_value

LOG = structlog.get_logger()


class _Amount(ZodModel):
  amount: ZNumber


def _zod_failure() -> Exception:
  parsed = safe_parse(_Amount, {"amount": "tio"})
  assert not parsed.success and parsed.error is not None
  return parsed.error


def _code(value: Any) -> str:
  return value["code"] if isinstance(value, dict) else value.code


def _rest(err: Any) -> tuple[str, int]:
  res = error_response(err, LOG, request_id="req-1")
  return json.loads(bytes(res.body))["error"]["code"], res.status_code


def _bad_argument(field: str, message: str) -> Exception:
  return pin_value(refusal, "bad_argument")(field, message)


CASES: list[tuple[str, Any, str]] = [
  ("a typed bookkeeping error", lambda: JournalEntryNotFoundError(), "JOURNAL_ENTRY_NOT_FOUND"),
  ("a Zod parse that threw past its site", _zod_failure, "VALIDATION_ERROR"),
  ("a .single() that matched no row", lambda: {"code": "PGRST116", "details": "The result contains 0 rows", "message": "no rows"}, "NOT_FOUND"),
  (
    "a delete other rows still reference",
    lambda: {
      "code": "23503",
      "message": 'update or delete on table "customers" violates foreign key constraint "invoices_customer_id_fkey" on table "invoices"',
      "details": 'Key (id)=(4bbade92-9d6c-43cd-b0ff-700d18c78a3c) is still referenced from table "invoices".',
    },
    "RECORD_STILL_REFERENCED",
  ),
  ("a unique violation", lambda: {"code": "23505", "message": 'duplicate key value violates unique constraint "x"'}, "VALIDATION_ERROR"),
  ("a serialization failure", lambda: {"code": "40001", "message": "could not serialize access"}, "TRANSIENT_ERROR"),
  ("a statement timeout", lambda: {"code": "57014", "message": "canceling statement due to statement timeout"}, "TRANSIENT_ERROR"),
  ("a refused connection", lambda: Exception("connect ECONNREFUSED 127.0.0.1:5432"), "TRANSIENT_ERROR"),
  # What AbortSignal.timeout rejects a fetch with (a DOMException named TimeoutError): here Python's TimeoutError.
  ("a call that ran out of time", lambda: TimeoutError("The operation was aborted due to timeout"), "TRANSIENT_ERROR"),
  ("a coded refusal", lambda: coded_refusal("PERIOD_NOT_LOCKED", "Period must be locked before closing"), "PERIOD_NOT_LOCKED"),
  ("an argument check", lambda: _bad_argument("invoice_id", "invoice_id is required"), "VALIDATION_ERROR"),
  (
    "a refusal written for the reader",
    lambda: user_facing(Exception("Kan inte låsa period: 2 banktransaktion(er) i perioden saknar bokföring."), "PERIOD_HAS_UNBOOKED_TRANSACTIONS"),
    "PERIOD_HAS_UNBOOKED_TRANSACTIONS",
  ),
  (
    "the period-lock trigger",
    lambda: {"code": "P0001", "message": 'Cannot write to locked/closed fiscal period "2025" (is_closed=t, locked_at=2026-01-31)'},
    "PERIOD_LOCKED",
  ),
]


@at_pin("classifyError, one classification behind every door")
class TestClassifyErrorTheSameCodeOnEveryDoor:
  @pytest.mark.parametrize(("make", "code"), [pytest.param(make, code, id=label) for label, make, code in CASES])
  def test_case(self, make: Any, code: str) -> None:
    err = make()
    assert _code(pin_value(errors, "classify_error")(err)) == code
    assert get_structured_error(err).code == code
    assert _rest(err)[0] == code

  def test_names_an_unidentified_failure_by_each_doors_own_fallback(self) -> None:
    err = Exception("Cannot read properties of undefined")
    assert _code(pin_value(errors, "classify_error")(err)) == "UNKNOWN_ERROR"
    assert get_structured_error(err).code == "UNKNOWN_ERROR"
    assert _rest(err) == ("INTERNAL_ERROR", 500)

  def test_keeps_an_unregistered_code_out_of_the_rest_contract(self) -> None:
    pin_value(errors, "classify_error")
    err = error_with("provider said no", code="SOME_PROVIDER_REFUSAL")
    assert get_structured_error(err).code == "SOME_PROVIDER_REFUSAL"
    assert _rest(err)[0] == "INTERNAL_ERROR"

  def test_reads_a_code_with_a_digit_inside_a_word_never_a_bare_sqlstate(self) -> None:
    classify_error = pin_value(errors, "classify_error")
    k3 = error_with("Komponenterna stämmer inte.", code="INVALID_K3_COMPONENTS")
    assert _code(classify_error(k3)) == "INVALID_K3_COMPONENTS"
    assert _rest(k3) == ("INVALID_K3_COMPONENTS", 400)
    assert _code(classify_error(error_with("no data", code="P0002"))) != "P0002"

  def test_answers_the_registry_status_for_a_coded_refusal(self) -> None:
    pin_value(errors, "classify_error")
    assert _rest(coded_refusal("PERIOD_LOCK_ALREADY_LOCKED", "Period is already locked")) == ("PERIOD_LOCK_ALREADY_LOCKED", 409)

  def test_carries_an_argument_checks_field_issues_into_the_rest_details_and_message(self) -> None:
    res = error_response(_bad_argument("invoice_id", "invoice_id is required"), LOG, request_id="req-1")
    body = json.loads(bytes(res.body))
    assert res.status_code == 400
    assert body["error"]["details"]["issues"] == [{"field": "invoice_id", "message": "Obligatoriskt fält saknas."}]
    assert "invoice_id" in body["error"]["message"]
