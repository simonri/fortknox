"""Port of tests/pg/vat-filing-record-unique.pg.test.ts (accounted#154): one live filing record per company and VAT period
(idx_deadlines_vat_filing_period_unique, migration 20261109060000).

The index covers completed rows only. Pending rows of one period must keep coexisting: the deadline generator inserts a
period's replacement row before it deletes the old one, and an index over pending rows refused that insert for every VAT
company.

Not ported as such (1 case): "keeps one record when the migration meets duplicate filing records, dismissing the rest"
replays the migration's one-time cleanup over rows Fortknox never held (PLAN 1 Data). Its counterpart is the state it left:
a dismissed record does not stand in the way of the period's live one.
"""

from datetime import date
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.vat.race import committed
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INDEX = "idx_deadlines_vat_filing_period_unique"


async def insert_row(session: AsyncSession, seeded: Seeded, *, completed: bool, status: str, due_date: date = date(2026, 8, 17)) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO deadlines
      (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, tax_period, is_completed, completed_at, status, source)
    VALUES (:c, :u, 'Momsdeklaration Q2 2026', :due, 'tax', 'moms_quarterly', '2026-Q2', :completed, CASE WHEN :completed THEN now() END,
            :status, 'system')
    RETURNING id
    """,
    c=seeded.company_id,
    u=seeded.user_id,
    due=due_date,
    completed=completed,
    status=status,
  )


async def live_rows(session: AsyncSession, seeded: Seeded) -> int:
  return await scalar(
    session,
    """
    SELECT count(*) FROM deadlines
    WHERE company_id = :c AND tax_deadline_type = 'moms_quarterly' AND tax_period = '2026-Q2' AND dismissed_at IS NULL
    """,
    c=seeded.company_id,
  )


class TestVatFilingPeriodUniqueness:
  async def test_allows_only_one_live_completed_row_for_concurrent_confirmations_of_a_company_and_period(self, scratch_url: str) -> None:
    (seeded,) = await committed(scratch_url, seed_company)

    async def confirm(session: AsyncSession) -> UUID:
      return await insert_row(session, seeded, completed=True, status="confirmed")

    results = await committed(scratch_url, confirm, confirm)
    assert len([result for result in results if isinstance(result, UUID)]) == 1, results
    (rejected,) = [result for result in results if not isinstance(result, UUID)]
    assert isinstance(rejected, IntegrityError)
    assert INDEX in str(rejected)
    assert await committed(scratch_url, lambda session: live_rows(session, seeded)) == [1]

  async def test_lets_the_generator_insert_a_pending_replacement_before_it_deletes_the_old_pending_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_row(session, seeded, completed=False, status="upcoming", due_date=date(2026, 7, 13))
    await insert_row(session, seeded, completed=False, status="upcoming")
    assert await live_rows(session, seeded) == 2

  async def test_lets_a_filing_record_stand_next_to_a_stale_pending_row_of_the_same_period(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_row(session, seeded, completed=False, status="overdue", due_date=date(2026, 7, 13))
    await insert_row(session, seeded, completed=True, status="submitted")
    async with refused(session, INDEX) as refusal:
      await insert_row(session, seeded, completed=True, status="confirmed")
    assert refusal.sqlstate == "23505"

  async def test_a_dismissed_filing_record_leaves_the_period_to_the_live_one(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    submitted = await insert_row(session, seeded, completed=True, status="submitted")
    await session.execute(text("UPDATE deadlines SET dismissed_at = now() WHERE id = :id"), {"id": submitted})
    await insert_row(session, seeded, completed=True, status="confirmed")
    assert await live_rows(session, seeded) == 1
    async with refused(session, INDEX):
      await session.execute(text("UPDATE deadlines SET dismissed_at = NULL WHERE id = :id"), {"id": submitted})
