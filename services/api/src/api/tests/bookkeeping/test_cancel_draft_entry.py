"""Port of src/lib/bookkeeping/__tests__/cancel-draft-entry.test.ts (8 cases): cancelDraftEntry, the engine's single
writer for leaving the draft state without committing.

The TS queued Supabase replies; here the entry lives in the real database. The two race cases (the entry left
'draft' between the read and the CAS write) hand the engine a stale draft snapshot for its read while the database
row already moved on, which is exactly what the CAS has to catch. The period-lock refusal is the real
enforce_period_lock trigger.
"""

from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError, CannotCancelNonDraftError, JournalEntryNotFoundError
from api.tests.bookkeeping.engine_api05 import Emitted, entry_row, record_events
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  return record_events(monkeypatch)


def stale_read(monkeypatch: pytest.MonkeyPatch, snapshot: dict[str, Any]) -> None:
  """The engine's first read sees `snapshot` (the draft as it was), whatever the row has become since."""

  async def read(session: AsyncSession, company_id: Any, entry_id: str) -> dict[str, Any]:
    return snapshot

  monkeypatch.setattr(engine, "_load_entry_for_cancel", read)


async def test_cancels_a_draft_emits_journal_entry_cancelled_once_and_cases_on_status(session: AsyncSession, emitted: Emitted) -> None:
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s)
  result = await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(draft))
  assert result["status"] == "cancelled"
  assert result["id"] == str(draft)
  assert (await entry_row(session, draft))["status"] == "cancelled"
  assert [kind for kind, _ in emitted.events] == ["journal_entry.cancelled"]
  payload = emitted.of("journal_entry.cancelled")[0]
  assert (payload.entry, payload.user_id, payload.company_id) == (result, str(s.user_id), str(s.company_id))


async def test_is_idempotent_an_already_cancelled_entry_comes_back_unchanged_with_no_write_and_no_event(
  session: AsyncSession, emitted: Emitted, monkeypatch: pytest.MonkeyPatch
) -> None:
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s)
  await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": draft})
  before = await engine.entry_with_lines(session, str(draft))
  writes: list[str] = []
  execute = session.execute

  async def recording(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if str(statement).lstrip().upper().startswith("UPDATE"):
      writes.append(str(statement))
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", recording)
  result = await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(draft))
  assert result == before
  assert writes == []
  assert emitted.events == []


async def test_refuses_a_posted_entry_storno_is_the_only_way_out_of_posted(session: AsyncSession, emitted: Emitted) -> None:
  s = await seed_company(session)
  posted = await insert_posted_journal_entry(session, s, voucher_number=142)
  with pytest.raises(CannotCancelNonDraftError):
    await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(posted))
  # The point is not the error type: it is that nothing was written.
  assert (await entry_row(session, posted))["status"] == "posted"
  assert emitted.events == []


async def test_refuses_a_reversed_entry_for_the_same_reason(session: AsyncSession) -> None:
  s = await seed_company(session)
  posted = await insert_posted_journal_entry(session, s, voucher_number=142)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": posted})
  with pytest.raises(CannotCancelNonDraftError) as raised:
    await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(posted))
  assert (raised.value.code, raised.value.currentStatus) == ("CANNOT_CANCEL_NON_DRAFT", "reversed")


async def test_throws_journal_entry_not_found_for_an_unknown_id_or_another_tenants_entry(session: AsyncSession) -> None:
  s = await seed_company(session)
  other: Seeded = await seed_company(session)
  foreign = await insert_draft_journal_entry(session, other)
  with pytest.raises(JournalEntryNotFoundError):
    await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(foreign))
  with pytest.raises(JournalEntryNotFoundError):
    await engine.cancel_draft_entry(session, s.company_id, s.user_id, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
  assert (await entry_row(session, foreign))["status"] == "draft"


async def test_reports_the_concurrent_commit_rather_than_claiming_success_when_the_cas_matches_no_row(
  session: AsyncSession, emitted: Emitted, monkeypatch: pytest.MonkeyPatch
) -> None:
  s = await seed_company(session)
  # The entry was committed between the read and the write.
  posted = await insert_posted_journal_entry(session, s, voucher_number=7)
  snapshot = await engine.entry_with_lines(session, str(posted))
  assert snapshot is not None
  stale_read(monkeypatch, {**snapshot, "status": "draft", "voucher_number": 0})
  with pytest.raises(CannotCancelNonDraftError) as raised:
    await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(posted))
  assert (raised.value.code, raised.value.currentStatus) == ("CANNOT_CANCEL_NON_DRAFT", "posted")
  assert (await entry_row(session, posted))["status"] == "posted"
  assert emitted.events == []


async def test_treats_a_concurrent_cancel_as_the_desired_end_state(session: AsyncSession, emitted: Emitted, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s)
  snapshot = await engine.entry_with_lines(session, str(draft))
  assert snapshot is not None
  await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": draft})
  stale_read(monkeypatch, snapshot)
  result = await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(draft))
  assert result["status"] == "cancelled"
  assert emitted.events == []


async def test_surfaces_a_period_lock_refusal_as_a_bookkeeping_database_error_never_as_a_silent_success(session: AsyncSession, emitted: Emitted) -> None:
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s)
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE id = :id"), {"id": s.fiscal_period_id})
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await engine.cancel_draft_entry(session, s.company_id, s.user_id, str(draft))
  assert raised.value.operation == "cancel_draft_entry"
  assert (await entry_row(session, draft))["status"] == "draft"
  assert emitted.events == []
