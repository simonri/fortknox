"""cancelAbandonedAccrualDrafts (lib/bookkeeping/accruals/service.ts), ported early by bookkeeping.delta.02 for the
accrual posting cron's sweep. Its TS cases are in service.test.ts (bookkeeping.delta.17/18); these pin, against the
real database and its enforce_period_lock trigger, what the cron relies on: an accrual draft older than half an hour
in an open year is cancelled, a younger one and one of another source are left, and one behind a lock is counted,
never written."""

from datetime import UTC, datetime, timedelta

import pytest
from api.bookkeeping import accruals_service
from api.tests.fixtures.pg import insert_draft_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def age(session: AsyncSession, entry_id: object, created_at: datetime) -> None:
  await session.execute(text("UPDATE journal_entries SET created_at = :t WHERE id = :id"), {"t": created_at, "id": entry_id})


async def status(session: AsyncSession, entry_id: object) -> str:
  return (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one()


async def test_cancels_accrual_drafts_a_killed_run_left_and_leaves_the_rest(session: AsyncSession) -> None:
  now = datetime.now(UTC)
  s = await seed_company(session)
  abandoned = await insert_draft_journal_entry(session, s, source_type="accrual")
  fresh = await insert_draft_journal_entry(session, s, source_type="accrual")
  manual = await insert_draft_journal_entry(session, s, source_type="manual")
  too_old = await insert_draft_journal_entry(session, s, source_type="accrual")
  await age(session, abandoned, now - timedelta(hours=2))
  await age(session, fresh, now - timedelta(minutes=10))
  await age(session, manual, now - timedelta(hours=2))
  await age(session, too_old, now - timedelta(days=8))

  result = await accruals_service.cancel_abandoned_accrual_drafts(session, now=now)

  assert result == accruals_service.AbandonedDraftsResult(cancelled=1, failed=0, locked=0)
  assert [await status(session, e) for e in (abandoned, fresh, manual, too_old)] == ["cancelled", "draft", "draft", "draft"]


async def test_counts_a_draft_behind_a_locked_year_and_never_tries_it(session: AsyncSession) -> None:
  now = datetime.now(UTC)
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s, source_type="accrual")
  await age(session, draft, now - timedelta(hours=2))
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})

  result = await accruals_service.cancel_abandoned_accrual_drafts(session, now=now)

  assert result == accruals_service.AbandonedDraftsResult(cancelled=0, failed=0, locked=1)
  assert await status(session, draft) == "draft"


async def test_a_locked_draft_past_the_report_window_is_not_reported_again(session: AsyncSession) -> None:
  now = datetime.now(UTC)
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s, source_type="accrual")
  await age(session, draft, now - timedelta(hours=30))
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})

  assert await accruals_service.cancel_abandoned_accrual_drafts(session, now=now) == accruals_service.AbandonedDraftsResult()
