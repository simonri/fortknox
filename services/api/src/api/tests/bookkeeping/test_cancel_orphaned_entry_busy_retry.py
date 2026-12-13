"""Port of src/lib/bookkeeping/__tests__/cancel-orphaned-entry.busy-retry.test.ts (6 cases): the orphan storno under
the busy bank-account lock (cash-account-busy.ts).

The TS queued the two journal_entries reads (the original's status, a posted storno pointing at it) on a mocked
client; here they are real rows: a posted original, one the engine really reversed, and a posted storno header whose
original was left posted. The engine's reverseEntry is replaced as the TS mocked it. The retry loop is
cancel-orphaned-entry.ts at f55bc8614 (bookkeeping.delta.18), so the cases that count the retries are behind the pin
until that chunk lands; the three that see one call hold at both pins."""

import importlib
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.service import BookkeepingDatabaseError, EntryAlreadyReversedError
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RETRIES = behind_pin("files", "src/lib/bookkeeping/cancel-orphaned-entry.ts", "the orphan storno is tried again under the busy bank-account lock")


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


def _busy_lines() -> BookkeepingDatabaseError:
  return BookkeepingDatabaseError("create_reversal_lines", "CASH_ACCOUNT_OPERATION_BUSY", "PT409")


class _Engine:
  """vi.fn() for reverseEntry: one queued outcome per call, the last repeated (mockRejectedValue)."""

  def __init__(self, *outcomes: BaseException | dict[str, Any]) -> None:
    self.outcomes = list(outcomes)
    self.calls = 0

  async def __call__(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    outcome = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
    self.calls += 1
    if isinstance(outcome, BaseException):
      raise outcome
    return outcome


async def _seeded(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1930", "3001")
  return s


async def _run(session: AsyncSession, s: Seeded, entry_id: UUID) -> None:
  await reverse_orphaned_journal_entry(session, s.company_id, s.user_id, str(entry_id), "Manuell avstämning krävs.")


class TestReverseOrphanedJournalEntryBusyBankAccountLock:
  @RETRIES
  async def test_tries_the_storno_again_when_its_lines_insert_was_refused_busy_and_the_original_still_stands(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await _seeded(session)
    original = await entry(session, s, number=1)
    fake = _Engine(_busy_lines(), {"id": "storno-1"})
    monkeypatch.setattr(engine, "reverse_entry", fake)

    await _run(session, s, original)

    assert fake.calls == 2

  @RETRIES
  async def test_tries_again_after_a_compare_and_set_the_lock_refused_when_nothing_reversed_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await _seeded(session)
    original = await entry(session, s, number=1)
    fake = _Engine(EntryAlreadyReversedError(), {"id": "storno-1"})
    monkeypatch.setattr(engine, "reverse_entry", fake)

    await _run(session, s, original)

    assert fake.calls == 2

  async def test_stops_when_the_original_was_in_fact_reversed_meanwhile(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await _seeded(session)
    original = await entry(session, s, number=1)
    await engine.reverse_entry(session, s.company_id, s.user_id, str(original))
    fake = _Engine(EntryAlreadyReversedError())
    monkeypatch.setattr(engine, "reverse_entry", fake)

    await _run(session, s, original)

    assert fake.calls == 1

  async def test_never_stornos_twice_a_posted_storno_already_pointing_at_the_original_stops_the_retries(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await _seeded(session)
    original = await entry(session, s, number=1)
    await entry(session, s, number=2, source_type="storno", reverses_id=original)
    fake = _Engine(EntryAlreadyReversedError())
    monkeypatch.setattr(engine, "reverse_entry", fake)

    await _run(session, s, original)

    assert fake.calls == 1

  async def test_does_not_retry_a_refusal_that_is_not_the_lock(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await _seeded(session)
    original = await entry(session, s, number=1)
    fake = _Engine(RuntimeError("period locked"))
    monkeypatch.setattr(engine, "reverse_entry", fake)
    journal_reads: list[str] = []

    def count_journal_reads(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
      if "journal_entries" in statement:
        journal_reads.append(statement)

    connection = (await session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", count_journal_reads)
    try:
      await _run(session, s, original)
    finally:
      event.remove(connection, "before_cursor_execute", count_journal_reads)

    assert fake.calls == 1
    # expect(supabase.from).not.toHaveBeenCalled(): journal_entries is never read after this refusal.
    assert journal_reads == []

  @RETRIES
  async def test_gives_up_after_the_configured_waits_and_never_throws(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await _seeded(session)
    original = await entry(session, s, number=1)
    fake = _Engine(_busy_lines())
    monkeypatch.setattr(engine, "reverse_entry", fake)

    assert await _run(session, s, original) is None
    # The first try plus one per configured wait.
    assert fake.calls == 5
