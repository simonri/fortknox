"""Port of tests/pg/entry-date-in-fiscal-period.pg.test.ts (20261024140200): a journal entry that is not cancelled is
dated inside its fiscal year (insert, re-date, period move, draft -> posted), except a storno that mirrors its original's
date and period; and new fiscal year dates may not leave an entry that is inside the year today outside it. The year in
every test is 2026-01-01..2026-12-31.

commit_journal_entry is api.bookkeeping.journal_rpc's; the guards are the kept triggers enforce_entry_date_in_fiscal_period
and guard_fiscal_period_redate_entries. A signed-in member is `as_user`, the service role a session without a user.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import RpcError
from api.tests.bookkeeping.voucher_chain import status_of
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  insert_balanced_lines,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  refused,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OUTSIDE = "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
STRANDED = "FISCAL_PERIOD_DATES_BLOCKED"


async def insert_entry(
  session: AsyncSession, s: Seeded, entry_date: date, *, status: str = "draft", reverses_id: UUID | None = None, source_type: str = "manual"
) -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status, reverses_id)
      VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Test entry', :source_type, :status, :reverses)
    """),
    {
      "id": entry_id,
      "u": s.user_id,
      "c": s.company_id,
      "fp": s.fiscal_period_id,
      "d": entry_date,
      "source_type": source_type,
      "status": status,
      "reverses": reverses_id,
    },
  )
  return entry_id


async def insert_legacy_entry(session: AsyncSession, s: Seeded, entry_date: date, *, posted: bool = False) -> UUID:
  """A misdated row from before the rule, written with the guard off. A posted one gets a voucher number."""
  # ALTER TABLE refuses a table with pending trigger events: the deferred balance check runs before each.
  await commit_checks(session)
  await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER zz_enforce_entry_date_in_fiscal_period"))
  entry_id = await insert_entry(session, s, entry_date)
  await insert_balanced_lines(session, entry_id, 500)
  if posted:
    await session.execute(text("UPDATE journal_entries SET status = 'posted', voucher_number = 900 WHERE id = :id"), {"id": entry_id})
    await commit_checks(session)
  await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER zz_enforce_entry_date_in_fiscal_period"))
  return entry_id


async def commit(session: AsyncSession, s: Seeded, entry_id: UUID, method: str, actor: CommitActor) -> int:
  result = await run_with_actor(actor, lambda: journal_rpc.commit_journal_entry(session, s.company_id, entry_id, method))
  await commit_checks(session)
  return result["voucher_number"]


async def set_period_start(session: AsyncSession, s: Seeded, start: date) -> None:
  await session.execute(text("UPDATE fiscal_periods SET period_start = :d WHERE id = :id"), {"d": start, "id": s.fiscal_period_id})


class TestJournalEntriesStayInsideTheirFiscalYear:
  async def test_a_member_cannot_save_a_draft_dated_outside_its_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id), refused(session, OUTSIDE) as refusal:
      await insert_entry(session, s, date(2025, 12, 31))
    assert refusal.sqlstate == "23514"

  async def test_the_service_role_cannot_insert_a_posted_entry_dated_outside_its_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, OUTSIDE):
      await insert_entry(session, s, date(2027, 1, 2), status="posted")

  async def test_names_the_date_and_the_year_in_swedish(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id), refused(session) as refusal:
      await insert_entry(session, s, date(2025, 12, 31))
    assert (
      "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD: verifikationsdatumet 2025-12-31 ligger utanför räkenskapsåret 2026 (2026-01-01 till 2026-12-31)" in refusal.message
    )

  async def test_a_draft_can_be_neither_re_dated_outside_its_year_nor_moved_to_a_year_that_does_not_hold_its_date(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    previous_year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    draft_id = await insert_draft_journal_entry(session, s)

    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, OUTSIDE):
        await session.execute(text("UPDATE journal_entries SET entry_date = '2027-01-05' WHERE id = :id"), {"id": draft_id})
      async with refused(session, OUTSIDE):
        await session.execute(text("UPDATE journal_entries SET fiscal_period_id = :fp WHERE id = :id"), {"id": draft_id, "fp": previous_year})
      # Date and year moved together stay allowed.
      await session.execute(
        text("UPDATE journal_entries SET entry_date = '2025-11-30', fiscal_period_id = :fp WHERE id = :id"), {"id": draft_id, "fp": previous_year}
      )

  async def test_a_misdated_draft_from_before_the_rule_cannot_be_posted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft_id = await insert_legacy_entry(session, s, date(2025, 12, 20))
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match=OUTSIDE):
        await commit(session, s, draft_id, "user_accept", CommitActor("user", "Test"))
    assert await status_of(session, draft_id) == "draft"

  async def test_in_year_drafts_are_saved_re_dated_and_posted_as_before(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      entry_id = await insert_entry(session, s, date(2026, 1, 1))
      await insert_lines(session, entry_id, (Line("1930", debit_amount=750), Line("3001", credit_amount=750)))
      await session.execute(text("UPDATE journal_entries SET entry_date = '2026-12-31' WHERE id = :id"), {"id": entry_id})
      assert await commit(session, s, entry_id, "user_accept", CommitActor("user", "Test")) > 0

  async def test_a_misdated_original_is_reversed_by_a_storno_that_mirrors_its_date_and_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original_id = await insert_legacy_entry(session, s, date(2025, 12, 20), posted=True)
    storno_id = await insert_entry(session, s, date(2025, 12, 20), reverses_id=original_id, source_type="storno")
    await insert_lines(session, storno_id, (Line("1930", credit_amount=500), Line("3001", debit_amount=500)))

    await commit(session, s, storno_id, "api_key", CommitActor("system", "Test"))
    # The original's posted -> reversed flip is not a date write.
    await session.execute(
      text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id"), {"storno": storno_id, "id": original_id}
    )

    assert (await status_of(session, storno_id), await status_of(session, original_id)) == ("posted", "reversed")

  async def test_a_storno_dated_outside_the_year_on_another_day_than_its_original_is_refused(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original_id = await insert_legacy_entry(session, s, date(2025, 12, 20), posted=True)
    async with refused(session, OUTSIDE):
      await insert_entry(session, s, date(2025, 11, 30), reverses_id=original_id, source_type="storno")

  async def test_a_cancelled_draft_is_left_alone(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft_id = await insert_legacy_entry(session, s, date(2025, 12, 20))
    async with as_user(session, s.user_id, s.company_id):
      await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": draft_id})
    assert await status_of(session, draft_id) == "cancelled"


class TestFiscalYearDatesKeepTheirEntriesInside:
  async def test_a_direct_update_that_would_leave_an_entry_outside_the_year_is_refused(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 1))
    await insert_balanced_lines(session, draft_id)
    async with as_user(session, s.user_id, s.company_id), refused(session, STRANDED) as refusal:
      await session.execute(text("UPDATE fiscal_periods SET period_end = '2026-05-31' WHERE id = :id"), {"id": s.fiscal_period_id})
    assert refusal.sqlstate == "23514"

  async def test_dates_that_keep_every_entry_inside_are_accepted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 1))
    async with as_user(session, s.user_id, s.company_id):
      await session.execute(text("UPDATE fiscal_periods SET period_start = '2026-02-01', period_end = '2027-03-31' WHERE id = :id"), {"id": s.fiscal_period_id})

  async def test_an_entry_already_outside_the_year_does_not_block_an_unrelated_change_one_inside_does(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_legacy_entry(session, s, date(2025, 12, 15), posted=True)

    # The TS rolled this accepted change back with its transaction; the savepoint does here.
    async with as_user(session, s.user_id, s.company_id):
      accepted = await session.begin_nested()
      await set_period_start(session, s, date(2026, 2, 1))
      await accepted.rollback()

    await insert_draft_journal_entry(session, s, entry_date=date(2026, 1, 15))
    async with as_user(session, s.user_id, s.company_id), refused(session, STRANDED):
      await set_period_start(session, s, date(2026, 2, 1))
