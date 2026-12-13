"""Port of src/lib/bookkeeping/__tests__/engine-line-insert-busy-retry.test.ts (4 cases): the verifikat line insert
under the company's busy lock (for #206).

lock_cash_history_for_journal_line refuses the insert with CASH_ACCOUNT_OPERATION_BUSY while another booking of the
same company is being numbered. The engine tries the same insert again on the shared bounded waits
(cash-account-busy.ts): the header is written once, the draft is cancelled only when the waits run out, and the caller
then gets the original refusal.

The TS answered the line inserts from a queue on a mocked client. Here the inserts reach Postgres, where a trigger
refuses the first `n` of them with PT409 CASH_ACCOUNT_OPERATION_BUSY (its count is a sequence, which the refused
insert's rollback does not undo), and each attempt's rows are recorded by wrapping the engine's one insert call. The
retry is engine.ts at f55bc8614 (bookkeeping.delta.20), so the cases that need it are behind the pin until that chunk
lands; "does not try again for any other refusal" holds at both pins.
"""

import importlib
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.engine_api05 import seeded
from api.tests.fixtures.pg import Seeded
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RETRY = behind_pin("files", "src/lib/bookkeeping/engine.ts", "the line insert is tried again under the busy lock")
# CASH_ACCOUNT_BUSY_RETRY.delaysMs at f55bc8614: four waits.
DEFAULT_WAITS = 4


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  """CASH_ACCOUNT_BUSY_RETRY.delaysMs = [0, 0, 0, 0] (bookkeeping.api.14 ports cash-account-busy.ts)."""
  try:
    busy = importlib.import_module("api.bookkeeping.cash_account_busy")
  except ModuleNotFoundError:
    yield
    return
  monkeypatch.setattr(busy.CASH_ACCOUNT_BUSY_RETRY, "delays_ms", [0, 0, 0, 0])
  yield


def configured_waits() -> int:
  try:
    return len(importlib.import_module("api.bookkeeping.cash_account_busy").CASH_ACCOUNT_BUSY_RETRY.delays_ms)
  except ModuleNotFoundError:
    return DEFAULT_WAITS


def make_input(s: Seeded) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-06-15",
    "description": "Bank row",
    "source_type": "bank_transaction",
    # Explicit, so the series is not read from company_settings.
    "voucher_series": "A",
    "lines": [
      {"account_number": "4010", "debit_amount": 100, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
    ],
  }


async def refuse_line_inserts(session: AsyncSession, n: int, *, code: str = "PT409", message: str = "CASH_ACCOUNT_OPERATION_BUSY") -> None:
  """From here on, the first `n` line inserts are refused with (code, message); later ones go through."""
  name = f"busy_{uuid4().hex}"
  await session.execute(text(f"CREATE SEQUENCE {name}"))
  await session.execute(
    text(f"""
      CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF nextval('{name}') <= {n} THEN
          RAISE EXCEPTION '{message}' USING ERRCODE = '{code}';
        END IF;
        RETURN NEW;
      END $$
    """)
  )
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE INSERT ON journal_entry_lines FOR EACH ROW EXECUTE FUNCTION {name}()"))


def record_line_inserts(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
  """The rows of every line insert the engine attempted, in order."""
  attempts: list[list[dict[str, Any]]] = []
  original = engine._insert_lines

  async def recording(session: AsyncSession, entry_id: str, values: list[dict[str, Any]]) -> None:
    attempts.append([{"journal_entry_id": entry_id, **value} for value in values])
    await original(session, entry_id, values)

  monkeypatch.setattr(engine, "_insert_lines", recording)
  return attempts


async def headers(session: AsyncSession, s: Seeded) -> list[str]:
  """The status of every journal_entries header of the company."""
  rows = await session.execute(text("SELECT status FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})
  return [r[0] for r in rows]


class TestCreateDraftEntryUnderTheBusyLock:
  @RETRY
  async def test_tries_the_same_insert_again_and_keeps_the_one_draft_header(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "4010")
    await refuse_line_inserts(session, 2)
    attempts = record_line_inserts(monkeypatch)

    entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s))

    assert len(attempts) == 3
    # The very same rows each time, under the one header.
    assert attempts[1] == attempts[0]
    assert attempts[2] == attempts[0]
    # One header, never cancelled on the way, and its lines are there.
    assert await headers(session, s) == ["draft"]
    assert len(entry["lines"]) == 2

  @RETRY
  async def test_gives_up_after_the_bounded_waits_with_the_original_refusal_and_cancels_the_draft(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, "1930", "4010")
    await refuse_line_inserts(session, 10)
    attempts = record_line_inserts(monkeypatch)

    with pytest.raises(BookkeepingDatabaseError) as failure:
      await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s))

    # isCashAccountBusy: the PT409 refusal keeps the name the database raised it with.
    assert failure.value.code == "CASH_ACCOUNT_OPERATION_BUSY"
    assert failure.value.pgCode == "PT409"
    # The first try plus one per configured wait, no more.
    assert len(attempts) == 1 + configured_waits()
    assert await headers(session, s) == ["cancelled"]

  async def test_does_not_try_again_for_any_other_refusal(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "4010")
    await refuse_line_inserts(session, 1, code="23514", message="check constraint")
    attempts = record_line_inserts(monkeypatch)

    with pytest.raises(BookkeepingDatabaseError):
      await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s))

    assert len(attempts) == 1
    assert await headers(session, s) == ["cancelled"]


class TestUpdateDraftEntryUnderTheBusyLock:
  @RETRY
  async def test_tries_the_insert_again_so_a_busy_moment_does_not_leave_the_draft_without_lines(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, "1930", "4010")
    draft = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s))
    await refuse_line_inserts(session, 1)
    attempts = record_line_inserts(monkeypatch)

    entry = await engine.update_draft_entry(session, s.company_id, s.user_id, draft["id"], make_input(s))

    assert entry["id"] == draft["id"]
    assert len(attempts) == 2
    assert attempts[1] == attempts[0]
    assert len(entry["lines"]) == 2
