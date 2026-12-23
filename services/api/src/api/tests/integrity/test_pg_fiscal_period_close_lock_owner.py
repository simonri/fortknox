"""Port of tests/pg/fiscal-period-close-lock-owner.pg.test.ts (issue #199, audit LED-2; migration 20261109153600): the
fiscal year's close and lock, and the voucher counter, change only through their functions.

guard_fiscal_period_close_lock and guard_voucher_sequence_writer refuse a direct write only when current_user is one of
Supabase's client roles, which Fortknox does not have (PLAN 4.1 step 4; DECISIONS platform.schema.04). So each case is
split: the transitions the app makes with a plain UPDATE, the numbering functions and support's administrative undo run
here, and each refusal is a strict xfail of its own with Accounted's expected value, which fails on nothing but the
statement going through (FOLLOWUPS platform.schema.04 names what must refuse them instead).
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_GATED = pytest.mark.xfail(
  strict=True,
  raises=pytest.fail.Exception,
  reason="the guard refuses only Supabase's client roles (current_user IN ('anon', 'authenticated', 'service_role')), which Fortknox does not have (FOLLOWUPS)",
)

STATE = "FISCAL_PERIOD_STATE_GUARDED"
COUNTER = "VOUCHER_SEQUENCE_GUARDED"


def period_update(assignments: str) -> str:
  return f"UPDATE fiscal_periods SET {assignments} WHERE id = :p"


LOCK = period_update("locked_at = now()")
UNLOCK = period_update("locked_at = NULL")
LINK = period_update("closing_entry_id = :bokslut")
LINK_MANUAL = period_update("closing_entry_id = :manual")
CLOSE = period_update("is_closed = true, closed_at = now()")
REOPEN = period_update("is_closed = false, closed_at = NULL, locked_at = NULL")
# mark_period_closed_externally and reopen_externally_closed_period, as the app sends them.
KLARMARKERA = period_update("is_closed = true, closed_at = now(), closed_externally = true, locked_at = coalesce(locked_at, now())")
UNDO_KLARMARKERA = period_update("is_closed = false, closed_at = NULL, closed_externally = false, locked_at = NULL")


@dataclass(frozen=True, slots=True)
class Seed:
  """An owner, the open 2026 year, 2024 empty, and 2025 with a verifikat and its posted bokslutsverifikat (not yet linked)."""

  session: AsyncSession
  company: Seeded
  years: dict[int, UUID]
  bokslut: UUID
  manual: UUID

  async def write(self, sql: str, year: int) -> None:
    params = {"p": self.years[year], "bokslut": self.bokslut, "manual": self.manual}
    statement = text(sql)
    result: Any = await self.session.execute(statement, {name: params[name] for name in statement.compile().params})
    assert result.rowcount == 1

  async def state(self, year: int) -> dict[str, Any]:
    [row] = await rows(
      self.session,
      """
      SELECT is_closed, locked_at IS NOT NULL AS locked, closed_at IS NOT NULL AS has_closed_at, closing_entry_id, closed_externally
        FROM fiscal_periods WHERE id = :p
      """,
      p=self.years[year],
    )
    return row


async def seed(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  years = {2026: s.fiscal_period_id}
  for y in (2024, 2025):
    years[y] = await insert_fiscal_period(session, s.user_id, s.company_id, name=str(y), period_start=date(y, 1, 1), period_end=date(y, 12, 31))
  bokslut = await insert_posted_journal_entry(
    session,
    s,
    fiscal_period_id=years[2025],
    entry_date=date(2025, 12, 31),
    description="Årsbokslut 2025",
    source_type="year_end",
    voucher_number=9001,
    lines=(Line("3001", debit_amount=1000), Line("2099", credit_amount=1000)),
  )
  manual = await insert_posted_journal_entry(session, s, fiscal_period_id=years[2025], entry_date=date(2025, 6, 30), voucher_number=1)
  return Seed(session, s, years, bokslut, manual)


def state(*, is_closed: bool, locked: bool, closing_entry_id: UUID | None = None, closed_externally: bool = False) -> dict[str, Any]:
  return {
    "is_closed": is_closed,
    "locked": locked,
    "has_closed_at": is_closed,
    "closing_entry_id": closing_entry_id,
    "closed_externally": closed_externally,
  }


class TestTheCloseAndLockChangeOnlyAsTheAppChangesThem:
  async def test_lets_the_year_end_run_link_its_bokslut_lock_and_close(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.company.user_id, s.company.company_id):
      for sql in (LINK, LOCK, CLOSE):
        await s.write(sql, 2025)
    assert await s.state(2025) == state(is_closed=True, locked=True, closing_entry_id=s.bokslut)

  async def test_locks_and_unlocks_an_open_year(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.company.user_id, s.company.company_id):
      await s.write(LOCK, 2026)
      assert await s.state(2026) == state(is_closed=False, locked=True)
      await s.write(UNLOCK, 2026)
    assert await s.state(2026) == state(is_closed=False, locked=False)

  async def test_klarmarkerar_an_ended_migrated_year_and_undoes_it(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.company.user_id, s.company.company_id):
      await s.write(KLARMARKERA, 2024)
      assert await s.state(2024) == state(is_closed=True, locked=True, closed_externally=True)
      await s.write(UNDO_KLARMARKERA, 2024)
    assert await s.state(2024) == state(is_closed=False, locked=False)

  async def test_starts_a_new_fiscal_period_open_unlocked_and_without_a_closing_entry(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.company.user_id, s.company.company_id):
      s.years[2027] = await insert_fiscal_period(
        session, s.company.user_id, s.company.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31)
      )
    assert await s.state(2027) == state(is_closed=False, locked=False)

  async def test_supports_administrative_undo_of_a_bokslut_opens_and_unlocks_and_keeps_the_closing_entry(self, session: AsyncSession) -> None:
    s = await seed(session)
    for sql in (LINK, LOCK, CLOSE, REOPEN):
      await s.write(sql, 2025)
    # The closing entry stays attached until its storno is posted (api.bookkeeping.year_end_undo).
    assert await s.state(2025) == state(is_closed=False, locked=False, closing_entry_id=s.bokslut)

  @ROLE_GATED
  @pytest.mark.parametrize(
    ("year", "before", "write", "message"),
    [
      pytest.param(2025, (LINK, LOCK, CLOSE), REOPEN, "reopen_closed_fiscal_year", id="reopening a year closed with a bokslut"),
      pytest.param(2025, (LINK, LOCK, CLOSE), UNDO_KLARMARKERA, STATE, id="undoing klarmarkera of a year closed with a bokslut"),
      pytest.param(2025, (LINK, LOCK, CLOSE), UNLOCK, STATE, id="unlocking a closed year"),
      pytest.param(2025, (LINK, LOCK, CLOSE), period_update("closed_at = now() - interval '1 day'"), STATE, id="rewriting the close time"),
      pytest.param(2025, (LINK, LOCK, CLOSE), period_update("closed_externally = true"), STATE, id="marking a bokslut as closed elsewhere"),
      pytest.param(2025, (), LINK_MANUAL, STATE, id="a closing entry that is not a bokslut"),
      pytest.param(2026, (), LINK, STATE, id="another year's bokslut"),
      pytest.param(2025, (LOCK,), CLOSE, STATE, id="a close without the bokslut"),
      pytest.param(2025, (LOCK, LINK), KLARMARKERA, STATE, id="klarmarkera of a year with its bokslut here"),
      pytest.param(2025, (LINK,), CLOSE, STATE, id="an unlocked close"),
      pytest.param(2026, (LOCK,), period_update("locked_at = now() - interval '1 day'"), STATE, id="rewriting the lock time"),
      pytest.param(2026, (LOCK,), period_update("closed_at = now()"), STATE, id="a close time on an open year"),
      pytest.param(2026, (), CLOSE, STATE, id="the service role closing a year without a bokslut"),
    ],
  )
  async def test_refuses_every_other_change(self, session: AsyncSession, year: int, before: tuple[str, ...], write: str, message: str) -> None:
    s = await seed(session)
    async with as_user(session, s.company.user_id, s.company.company_id):
      for sql in before:
        await s.write(sql, year)
      async with refused(session, message) as refusal:
        await s.write(write, year)
    assert refusal.sqlstate == "42501"

  @ROLE_GATED
  async def test_refuses_klarmarkera_of_a_year_that_is_still_running(self, session: AsyncSession) -> None:
    s = await seed(session)
    # Accounted's withSwedishToday, undone with the test's transaction.
    await session.execute(text("CREATE OR REPLACE FUNCTION public.stockholm_today() RETURNS date LANGUAGE sql STABLE AS $$ SELECT date '2024-12-31' $$"))
    async with as_user(session, s.company.user_id, s.company.company_id), refused(session, STATE) as refusal:
      await s.write(KLARMARKERA, 2024)
    assert refusal.sqlstate == "42501"

  @ROLE_GATED
  @pytest.mark.parametrize(
    ("columns", "values"),
    [("is_closed, closed_at", "true, now()"), ("locked_at", "now()"), ("closed_externally", "true")],
    ids=["closed", "locked", "externally"],
  )
  async def test_refuses_a_new_fiscal_period_that_does_not_start_open(self, session: AsyncSession, columns: str, values: str) -> None:
    s = await seed(session)
    async with as_user(session, s.company.user_id, s.company.company_id), refused(session, STATE) as refusal:
      await session.execute(
        text(f"""
          INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end, {columns})
          VALUES (:u, :c, '2027', '2027-01-01', '2027-12-31', {values})
        """),
        {"u": s.company.user_id, "c": s.company.company_id},
      )
    assert refusal.sqlstate == "42501"


COUNTER_ROW = "company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'"


async def seed_counter(session: AsyncSession) -> tuple[Seeded, dict[str, UUID]]:
  """A company whose 2026 A series stands at 3."""
  s = await seed_company(session)
  await session.execute(
    text("INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :fp, 'A', 3)"),
    {"u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id},
  )
  return s, {"c": s.company_id, "fp": s.fiscal_period_id}


class TestOnlyTheNumberingFunctionsWriteTheCounter:
  async def test_numbers_on_through_commit_journal_entry(self, session: AsyncSession) -> None:
    s, row = await seed_counter(session)
    draft = await insert_draft_journal_entry(session, s)
    await insert_balanced_lines(session, draft)
    async with as_user(session, s.user_id, s.company_id):
      assert (await commit_journal_entry(session, s.company_id, draft, "user_accept"))["voucher_number"] == 4
    assert await scalar(session, f"SELECT last_number FROM voucher_sequences WHERE {COUNTER_ROW}", **row) == 4

  @ROLE_GATED
  @pytest.mark.parametrize(
    "write",
    [
      pytest.param(f"UPDATE voucher_sequences SET last_number = 1 WHERE {COUNTER_ROW}", id="a rewind"),
      pytest.param(f"UPDATE voucher_sequences SET last_number = 500 WHERE {COUNTER_ROW}", id="a skip ahead"),
      pytest.param(
        """
        INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number)
        SELECT user_id, company_id, id, 'B', 100 FROM fiscal_periods WHERE company_id = :c AND id = :fp
        """,
        id="a new series",
      ),
      pytest.param(f"DELETE FROM voucher_sequences WHERE {COUNTER_ROW}", id="a delete"),
    ],
  )
  async def test_refuses_a_direct_write(self, session: AsyncSession, write: str) -> None:
    s, row = await seed_counter(session)
    async with as_user(session, s.user_id, s.company_id), refused(session, COUNTER) as refusal:
      await session.execute(text(write), row)
    assert refusal.sqlstate == "42501"
