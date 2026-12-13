"""lib/bookkeeping/__tests__/period-lock-refusal.test.ts (new at f55bc8614): a write behind a period lock, a closed year
or the company lock date is refused by the database triggers (enforce_period_lock, migration 017;
enforce_company_lock_date) as plain text under SQLSTATE P0001. The refusal is an answer, not a failure: every door
names it PERIOD_LOCKED.

2026-11-22 in production: a verifikat dated in a year that had been locked three minutes earlier. The draft insert was
refused and the dashboard door answered 500 BOOKKEEPING_DATABASE_ERROR, which the registry marks retryable, so the
server reported its own failure for a lock that holds.

BookkeepingDatabaseError names the lock with the f55bc8614 errors.ts (bookkeeping.delta.20); the cases that need it
are behind that pin. The sentence table itself (api.common.database_refusal) is at head already.
"""

import json
from typing import Any

import pytest
import structlog
from api.bookkeeping.service import BookkeepingDatabaseError, bookkeeping_error_response
from api.common.error_messages import get_error_message
from api.common.errors import error_response, get_structured_error, is_lock_date_refusal, is_period_lock_refusal
from api.tests.port_manifest import behind_pin

ERRORS_HEAD = behind_pin("files", "src/lib/bookkeeping/errors.ts", "BookkeepingDatabaseError names a lock refusal PERIOD_LOCKED (400)")

PERIOD_LOCK = 'Cannot write to locked/closed fiscal period "Räkenskapsår 2025" (is_closed=t, locked_at=2026-11-22 11:03:58.82+00)'
# enforce_company_lock_date's own text (20260401200000_settings_restructure.sql).
LOCK_DATE = "Bokföringen är låst t.o.m. 2025-12-31. Kan inte skapa verifikation med datum 2025-11-30."
DOCUMENT_LOCK = "Cannot attach documents to entries in a locked/closed fiscal period"

log = structlog.get_logger()


def body_of(response: Any) -> dict[str, Any]:
  return json.loads(bytes(response.body))


class TestALockRefusalFromTheDatabase:
  @ERRORS_HEAD
  def test_is_period_locked_for_a_period_lock_and_for_the_company_lock_date(self) -> None:
    assert BookkeepingDatabaseError("create_draft_entry", PERIOD_LOCK, "P0001").code == "PERIOD_LOCKED"
    assert BookkeepingDatabaseError("commit_entry", LOCK_DATE, "P0001").code == "PERIOD_LOCKED"

  @ERRORS_HEAD
  def test_keeps_the_document_trigger_its_own_code(self) -> None:
    assert BookkeepingDatabaseError("create_draft_entry", DOCUMENT_LOCK, "P0001").code == "DOC_UPLOAD_PERIOD_LOCKED"

  def test_leaves_every_other_database_failure_the_generic_database_error(self) -> None:
    assert BookkeepingDatabaseError("create_draft_entry", "duplicate key value violates unique constraint", "23505").code == "BOOKKEEPING_DATABASE_ERROR"
    assert BookkeepingDatabaseError("create_draft_entry", "Entry is not balanced", "P0001").code == "BOOKKEEPING_DATABASE_ERROR"
    assert BookkeepingDatabaseError("create_draft_entry", None).code == "BOOKKEEPING_DATABASE_ERROR"

  @ERRORS_HEAD
  def test_answers_400_period_locked_at_the_dashboard_doors_with_the_lock_in_the_sentence_the_form_shows(self) -> None:
    response = bookkeeping_error_response(BookkeepingDatabaseError("create_draft_entry", PERIOD_LOCK, "P0001"))
    body = body_of(response)
    assert response.status_code == 400
    assert (body["error"]["code"], body["error"]["details"]["operation"]) == ("PERIOD_LOCKED", "create_draft_entry")
    assert get_error_message(body) == "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."

  @ERRORS_HEAD
  def test_keeps_the_lock_date_in_the_sentence_for_a_write_behind_the_company_lock_date(self) -> None:
    response = bookkeeping_error_response(BookkeepingDatabaseError("commit_entry", LOCK_DATE, "P0001"))
    assert response.status_code == 400
    assert get_error_message(body_of(response)) == "Bokföringen är låst t.o.m. 2025-12-31."

  @ERRORS_HEAD
  def test_answers_400_period_locked_through_the_registry_at_the_v1_mcp_and_commit_doors(self) -> None:
    response = error_response(BookkeepingDatabaseError("create_draft_entry", PERIOD_LOCK, "P0001"), log)
    assert response.status_code == 400
    assert body_of(response)["error"]["code"] == "PERIOD_LOCKED"

  def test_still_answers_a_database_failure_as_the_retryable_500_it_is(self) -> None:
    response = bookkeeping_error_response(BookkeepingDatabaseError("create_draft_entry", "connection reset", "08006"))
    assert response.status_code == 500
    assert body_of(response)["error"]["code"] == "BOOKKEEPING_DATABASE_ERROR"


# The engine's posting functions check the lock themselves before they commit, in their own words: "Cannot <act> in a
# locked or closed fiscal period" and "Bookkeeping is locked through <date>", under 23514 (P0001 for the opening
# balance replacement). A draft inserted while the year was open meets them when the year is locked before its
# commit, and a disposal with nothing to post meets them first. They answered 500 BOOKKEEPING_DATABASE_ERROR,
# retryable, for a lock no retry passes.

# Each function's own text, as its latest migration raises it.
PERIOD_LOCKS = [
  ("commit_asset_disposal", "Cannot dispose asset in a locked or closed fiscal period"),
  ("commit_asset_component_replacement", "Cannot derecognise a component in a locked or closed fiscal period"),
  ("commit_asset_value_adjustment", "Cannot adjust an asset in a locked or closed fiscal period"),
  ("commit_deferred_tax", "Cannot post deferred tax in a locked or closed fiscal period"),
  ("commit_contract_revenue", "Cannot post contract revenue in a locked or closed fiscal period"),
  ("commit_k3_transition", "Cannot book the K3 transition in a locked or closed fiscal period"),
]
ENGINE_LOCK_DATE = "Bookkeeping is locked through 2025-12-31"


class TestALockRefusalRaisedByAnEnginePostingFunction:
  @ERRORS_HEAD
  @pytest.mark.parametrize(("operation", "message"), PERIOD_LOCKS)
  def test_is_period_locked_for(self, operation: str, message: str) -> None:
    refusal = BookkeepingDatabaseError(operation, message, "23514")
    assert refusal.code == "PERIOD_LOCKED"
    assert is_period_lock_refusal(refusal) is True
    assert is_lock_date_refusal(refusal) is False

  @ERRORS_HEAD
  def test_is_period_locked_for_the_company_lock_date_and_reads_as_the_lock_date(self) -> None:
    for refusal in (
      BookkeepingDatabaseError("commit_deferred_tax", ENGINE_LOCK_DATE, "23514"),
      BookkeepingDatabaseError("replace_opening_balance", ENGINE_LOCK_DATE, "P0001"),
    ):
      assert refusal.code == "PERIOD_LOCKED"
      assert is_lock_date_refusal(refusal) is True

  @ERRORS_HEAD
  def test_answers_400_period_locked_not_retryable_at_every_door(self) -> None:
    refusal = BookkeepingDatabaseError("commit_asset_disposal", PERIOD_LOCKS[0][1], "23514")

    dashboard = error_response(refusal, log)
    assert dashboard.status_code == 400
    assert body_of(dashboard)["error"]["code"] == "PERIOD_LOCKED"

    engine_door = bookkeeping_error_response(refusal)
    assert engine_door.status_code == 400
    assert get_error_message(body_of(engine_door)) == "Bokföringen är låst för denna period."

    structured = get_structured_error(refusal)
    assert (structured.code, structured.retryable) == ("PERIOD_LOCKED", False)

  def test_leaves_the_same_functions_other_refusals_as_they_were(self) -> None:
    assert BookkeepingDatabaseError("commit_asset_disposal", "Disposal VAT cannot exceed gross proceeds", "23514").code == "BOOKKEEPING_DATABASE_ERROR"
    assert BookkeepingDatabaseError("commit_deferred_tax", "Fiscal period not found: 0c1e", "P0002").code == "BOOKKEEPING_DATABASE_ERROR"
