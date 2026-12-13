"""Port of src/lib/bookkeeping/__tests__/engine-refusal-log-level.test.ts (4 cases): the log level of a failed commit.

A refusal the database raises on purpose (a PT409 conflict, a period lock, the bank-booking guard's
BANK_BOOKING_CONTEXT_REQUIRED) is an expected answer the doors turn into a 4xx, so the engine logs it at warning; any
other failure stays an error. The draft is a real row and commit_journal_entry is replaced by one that raises the
refusal, as the TS's mocked rpc answered it. The warning level is engine.ts at f55bc8614 (bookkeeping.delta.20), so
the three refusal cases are behind the pin until that chunk lands; the error case holds at both pins.
"""

from typing import Any

import pytest
import structlog
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.engine_api05 import seeded
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMMIT_FAILED = "commit_journal_entry RPC failed"
WARN_LEVEL = behind_pin("files", "src/lib/bookkeeping/engine.ts", "an expected refusal of the commit is logged at warning")


async def failing_commit(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, code: str, message: str
) -> tuple[pytest.ExceptionInfo[BookkeepingDatabaseError], list[Any]]:
  """A manual draft committed against a commit_journal_entry that refuses with (code, message): the commit's error and
  the logs that named the failed commit (commit_entry may log other things first)."""
  s = await seeded(session, "1930", "4010")
  draft = await engine.create_draft_entry(
    session,
    s.company_id,
    s.user_id,
    {
      "fiscal_period_id": str(s.fiscal_period_id),
      "entry_date": "2026-06-15",
      "description": "Bankrad",
      "source_type": "manual",
      "voucher_series": "A",
      "lines": [
        {"account_number": "4010", "debit_amount": 100, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
      ],
    },
  )

  async def refuse(*_args: Any, **_kwargs: Any) -> Any:
    raise journal_rpc.RpcError(message, code)

  monkeypatch.setattr(journal_rpc, "commit_journal_entry", refuse)
  with structlog.testing.capture_logs() as logs, pytest.raises(BookkeepingDatabaseError) as failure:
    await engine.commit_entry(session, s.company_id, s.user_id, draft["id"])
  return failure, [entry for entry in logs if entry["event"] == COMMIT_FAILED]


def at(logs: list[Any], level: str) -> list[Any]:
  return [entry for entry in logs if entry["log_level"] == level]


class TestTheLogLevelOfAFailedCommit:
  @WARN_LEVEL
  async def test_a_pt409_conflict_is_a_warning(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    _, logs = await failing_commit(session, monkeypatch, "PT409", "CASH_ACCOUNT_OPERATION_BUSY")
    assert [entry["pgCode"] for entry in at(logs, "warning")] == ["PT409"]
    assert at(logs, "error") == []

  @WARN_LEVEL
  async def test_a_write_behind_a_period_lock_is_a_warning(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    _, logs = await failing_commit(
      session, monkeypatch, "P0001", 'Cannot write to locked/closed fiscal period "2025" (is_closed=t, locked_at=2026-10-16)'
    )
    assert len(at(logs, "warning")) == 1
    assert at(logs, "error") == []

  @WARN_LEVEL
  async def test_the_bank_booking_guards_refusal_of_a_draft_that_does_not_name_its_bank_row_is_a_warning(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Answered 409 BANK_BOOKING_CONTEXT_REQUIRED, with what to do instead: no retry posts it.
    failure, logs = await failing_commit(session, monkeypatch, "23514", "BANK_BOOKING_CONTEXT_REQUIRED")
    assert failure.value.code == "BANK_BOOKING_CONTEXT_REQUIRED"
    assert [entry["pgCode"] for entry in at(logs, "warning")] == ["23514"]
    assert at(logs, "error") == []

  async def test_any_other_database_failure_stays_an_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    _, logs = await failing_commit(session, monkeypatch, "23514", "BANK_BOOKING_CASH_ACCOUNT_MISSING")
    assert [entry["pgCode"] for entry in at(logs, "error")] == ["23514"]
    assert at(logs, "warning") == []
