"""Port of tests/pg/fiscal-year-law.pg.test.ts: enforce_fiscal_year_law (kept SQL), BFL 3 kap. under every door, a
stored year never re-judged.

'counts like exceedsFiscalYearCap on every shape around the line' compares the trigger with
api.bookkeeping.validate_period_duration.exceeds_fiscal_year_cap, which arrives with that file's delta row
(src/lib/bookkeeping/validate-period-duration.ts, bookkeeping.delta): the comparison is held behind the pin until then.
The trigger's own sweep over the shapes, against the SQL month count, runs now. 'holds for a member writing through
RLS' runs as the signed-in member (app.user_id); there is no RLS hop (PLAN 4.1 step 4).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from uuid import UUID

import pytest
from api.bookkeeping import validate_period_duration
from api.common.dates import add_days_iso, add_months_iso
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_fiscal_period, insert_user, refused
from api.tests.port_manifest import behind_pin
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

pytestmark = pytest.mark.asyncio

EXCEEDS_CAP = behind_pin("files", "src/lib/bookkeeping/validate-period-duration.ts", "exceedsFiscalYearCap")

_INSERT_PERIOD = text("INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end) VALUES (:u, :c, :name, :start, :end) RETURNING id")


class Who:
  def __init__(self, user_id: UUID, company_id: UUID) -> None:
    self.user_id = user_id
    self.company_id = company_id


async def company(session: AsyncSession, entity_type: str) -> Who:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  return Who(user_id, company_id)


async def add_year(session: AsyncSession, who: Who, start: str, end: str) -> UUID:
  return await insert_fiscal_period(
    session, who.user_id, who.company_id, period_start=date.fromisoformat(start), period_end=date.fromisoformat(end), name=f"{start} {end}"
  )


async def stored_before_the_rule(session: AsyncSession, who: Who, start: str, end: str) -> UUID:
  """A row from before the rule: written past the trigger."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  try:
    return await session.scalar(
      _INSERT_PERIOD, {"u": who.user_id, "c": who.company_id, "name": "old", "start": date.fromisoformat(start), "end": date.fromisoformat(end)}
    )
  finally:
    await session.execute(text("SET LOCAL session_replication_role = origin"))


@asynccontextmanager
async def rolled_back(session: AsyncSession) -> AsyncIterator[None]:
  savepoint = await session.begin_nested()
  try:
    yield
  finally:
    await savepoint.rollback()


def shapes() -> list[tuple[str, str]]:
  out: list[tuple[str, str]] = []
  for start in ("2024-01-01", "2024-01-31", "2024-02-15", "2024-02-29", "2024-03-31", "2024-08-31", "2024-12-01"):
    for months in (16, 17, 18, 19):
      # The last day of the month `months` calendar months on.
      out.append((start, add_days_iso(add_months_iso(f"{start[:7]}-01", months), -1)))
  return out


async def sql_refusals(session: AsyncSession, cases: list[tuple[str, str]]) -> list[tuple[str, str, bool]]:
  rows = await session.execute(
    text("""
      SELECT start, stop,
             ((extract(year FROM stop::date)::int - extract(year FROM start::date)::int) * 12
              + (extract(month FROM stop::date)::int - extract(month FROM start::date)::int) + 1) > 18 AS refused
        FROM unnest(:starts, :stops) AS shape(start, stop)
    """).bindparams(bindparam("starts", type_=ARRAY(Text())), bindparam("stops", type_=ARRAY(Text()))),
    {"starts": [s for s, _ in cases], "stops": [e for _, e in cases]},
  )
  return [(r.start, r.stop, r.refused) for r in rows]


async def assert_trigger_agrees(session: AsyncSession, who: Who, start: str, end: str, too_long: bool) -> None:
  params = {"u": who.user_id, "c": who.company_id, "name": "x", "start": date.fromisoformat(start), "end": date.fromisoformat(end)}
  if too_long:
    async with refused(session, "FISCAL_PERIOD_TOO_LONG"):
      await session.execute(_INSERT_PERIOD, params)
  else:
    async with rolled_back(session):
      assert await session.scalar(_INSERT_PERIOD, params) is not None


class TestAtMost18Months:
  async def test_takes_18_months_a_mid_month_start_counting_its_month_in_full(self, session: AsyncSession) -> None:
    who = await company(session, "aktiebolag")
    assert await add_year(session, who, "2024-03-01", "2025-08-31")
    other = await company(session, "aktiebolag")
    assert await add_year(session, other, "2024-03-15", "2025-08-31")

  async def test_refuses_19_also_for_a_first_year(self, session: AsyncSession) -> None:
    who = await company(session, "aktiebolag")
    async with refused(session, "FISCAL_PERIOD_TOO_LONG"):
      await add_year(session, who, "2024-03-01", "2025-09-30")
    async with refused(session, "FISCAL_PERIOD_TOO_LONG"):
      await add_year(session, who, "2024-01-31", "2025-07-31")

  @EXCEEDS_CAP
  async def test_counts_like_exceeds_fiscal_year_cap_on_every_shape_around_the_line(self, session: AsyncSession) -> None:
    who = await company(session, "aktiebolag")
    exceeds_fiscal_year_cap = validate_period_duration.exceeds_fiscal_year_cap  # type: ignore[attr-defined]
    for start, stop, too_long in await sql_refusals(session, shapes()):
      assert (start, stop, too_long) == (start, stop, exceeds_fiscal_year_cap(start, stop))
    for start, end in shapes():
      await assert_trigger_agrees(session, who, start, end, exceeds_fiscal_year_cap(start, end))

  async def test_the_trigger_counts_like_the_month_formula_on_every_shape_around_the_line(self, session: AsyncSession) -> None:
    # Added in the port: the trigger half of the case above, against the SQL month count, while the TS helper is
    # behind the pin.
    who = await company(session, "aktiebolag")
    refusals = await sql_refusals(session, shapes())
    assert {too_long for _, _, too_long in refusals} == {True, False}
    for start, stop, too_long in refusals:
      await assert_trigger_agrees(session, who, start, stop, too_long)


class TestTheCalendarYearOfAnEnskildFirma:
  async def test_refuses_a_year_ending_anywhere_but_31_december(self, session: AsyncSession) -> None:
    who = await company(session, "enskild_firma")
    async with refused(session, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR"):
      await add_year(session, who, "2026-01-01", "2026-06-30")
    async with refused(session, "31 december"):
      await add_year(session, who, "2025-09-01", "2026-08-31")

  async def test_refuses_a_later_year_starting_after_1_january(self, session: AsyncSession) -> None:
    who = await company(session, "enskild_firma")
    await add_year(session, who, "2025-01-01", "2025-12-31")
    async with refused(session, "bara det första"):
      await add_year(session, who, "2026-02-01", "2026-12-31")

  async def test_takes_a_first_year_from_any_day_to_31_december_also_ahead_of_a_later_year(self, session: AsyncSession) -> None:
    who = await company(session, "enskild_firma")
    await add_year(session, who, "2026-01-01", "2026-12-31")
    assert await add_year(session, who, "2024-07-14", "2025-12-31")

  async def test_leaves_an_aktiebolag_its_broken_year(self, session: AsyncSession) -> None:
    who = await company(session, "aktiebolag")
    assert await add_year(session, who, "2025-09-01", "2026-08-31")
    assert await add_year(session, who, "2026-09-01", "2027-08-31")

  async def test_holds_for_a_signed_in_member(self, session: AsyncSession) -> None:
    who = await company(session, "enskild_firma")
    async with as_user(session, who.user_id, who.company_id):
      async with refused(session, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR"):
        await session.execute(
          _INSERT_PERIOD, {"u": who.user_id, "c": who.company_id, "name": "x", "start": date(2026, 1, 1), "end": date(2026, 6, 30)}
        )


class TestAStoredYearIsNotReJudged:
  async def test_lets_an_edit_past_a_year_of_36_months_that_leaves_its_dates_alone(self, session: AsyncSession) -> None:
    who = await company(session, "aktiebolag")
    period_id = await stored_before_the_rule(session, who, "2024-01-01", "2026-12-31")
    await session.execute(text("UPDATE fiscal_periods SET name = 'nytt namn' WHERE id = :id"), {"id": period_id})
    # PostgREST wrote every column it was given, the dates included.
    await session.execute(text("UPDATE fiscal_periods SET period_end = '2026-12-31' WHERE id = :id"), {"id": period_id})
    async with refused(session, "FISCAL_PERIOD_TOO_LONG"):
      await session.execute(text("UPDATE fiscal_periods SET period_end = '2026-06-30' WHERE id = :id"), {"id": period_id})
    await session.execute(text("UPDATE fiscal_periods SET period_end = '2025-06-30' WHERE id = :id"), {"id": period_id})

  async def test_lets_an_enskild_firma_on_broken_years_keep_them_and_take_no_new_one(self, session: AsyncSession) -> None:
    who = await company(session, "enskild_firma")
    period_id = await stored_before_the_rule(session, who, "2024-09-01", "2025-08-31")
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": period_id})
    async with refused(session, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR"):
      await add_year(session, who, "2025-09-01", "2026-08-31")
