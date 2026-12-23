"""Port of src/lib/core/bookkeeping/__tests__/period-locks-for-dates.test.ts (7 cases): the period verdict for several
dates in two reads, against real settings and fiscal periods. It must answer each date exactly as
resolve_period_lock_for_date answers it alone, the failures included: a lock that could not be read is never open.

A failed read is the session refusing the statement. Two years covering one date, which the exclusion constraint keeps
out of the database, is the read answering a year twice.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import period_status
from api.bookkeeping.period_status import PeriodLockForDate, PeriodStatusForDate, resolve_period_lock_for_date, resolve_period_locks_for_dates
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOCKED_AT = datetime(2026, 11, 10, 9, 30, tzinfo=UTC)
UNREAD = PeriodStatusForDate(period_id=None, status="locked", lock_date=None, lookup_failed=True)


class Books:
  """A company, its lock date and its years."""

  def __init__(self, session: AsyncSession, company: UUID, user: UUID) -> None:
    self.session, self.company, self.user = session, company, user

  async def year(self, year: int, *, is_closed: bool = False, locked_at: datetime | None = None) -> str:
    period = await insert_fiscal_period(
      self.session, self.user, self.company, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year), is_closed=is_closed
    )
    if locked_at is not None:
      await self.session.execute(text("UPDATE fiscal_periods SET locked_at = :at WHERE id = :id"), {"at": locked_at, "id": period})
    return str(period)

  async def lock_through(self, day: str | None) -> None:
    await self.session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, CAST(CAST(:d AS text) AS date))"),
      {"c": self.company, "u": self.user, "d": day},
    )


async def books(session: AsyncSession) -> Books:
  user = await insert_user(session)
  company = await insert_company(session, user)
  await insert_company_member(session, company, user, "owner")
  return Books(session, company, user)


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
  """The statements the verdict ran, with their parameters."""
  seen: list[tuple[str, dict[str, Any]]] = []
  real = session.execute

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    if str(statement).startswith("SELECT"):
      seen.append((str(statement), params))
    return await real(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return seen


@pytest.fixture
def refuse(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
  """The session refuses the statements that read `table`."""

  def install(table: str, message: str) -> None:
    real = session.execute

    async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
      if f"FROM {table}" in str(statement):
        raise DBAPIError(str(statement), {}, Exception(message))
      return await real(statement, params, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)

  return install


async def test_reads_nothing_for_no_dates(session: AsyncSession, reads: list[Any]) -> None:
  assert await resolve_period_locks_for_dates(session, UUID(int=1), []) == {}
  assert reads == []


async def test_judges_every_date_from_one_settings_read_and_one_period_read_spanning_the_dates(session: AsyncSession, reads: list[Any]) -> None:
  b = await books(session)
  await b.year(2025, is_closed=True)
  y2026 = await b.year(2026)
  await b.lock_through("2026-10-31")
  reads.clear()

  locks = await resolve_period_locks_for_dates(session, b.company, ["2026-11-03", "2026-10-05", "2026-10-31", "2026-11-03"])

  # On or before the company lock date: locked through it, with the year for context.
  assert locks["2026-10-05"] == PeriodLockForDate(PeriodStatusForDate(period_id=y2026, status="locked", lock_date="2026-10-31"), "company_lock_date")
  assert locks["2026-10-31"].layer == "company_lock_date"
  # The day after it, in an open year.
  assert locks["2026-11-03"] == PeriodLockForDate(PeriodStatusForDate(period_id=y2026, status="open", lock_date=None), None)
  assert len(locks) == 3
  settings_read, period_read = reads
  assert "FROM company_settings" in settings_read[0]
  assert "FROM fiscal_periods" in period_read[0]
  # Every year that can cover one of the dates: starts by the last, ends from the first.
  assert period_read[1] == {"c": b.company, "last": "2026-11-03", "first": "2026-10-05"}


async def test_tells_a_years_own_lock_and_its_closing_apart_and_a_date_no_year_covers(session: AsyncSession) -> None:
  b = await books(session)
  y2025 = await b.year(2025, is_closed=True)
  y2026 = await b.year(2026, locked_at=LOCKED_AT)
  await b.lock_through(None)

  locks = await resolve_period_locks_for_dates(session, b.company, ["2025-06-01", "2026-06-01", "2027-01-15"])

  assert locks["2025-06-01"] == PeriodLockForDate(PeriodStatusForDate(period_id=y2025, status="closed", lock_date=None), "fiscal_period")
  assert locks["2026-06-01"] == PeriodLockForDate(PeriodStatusForDate(period_id=y2026, status="locked", lock_date="2026-11-10T09:30:00+00:00"), "fiscal_period")
  # Verified: no covering year. Open, as the single read answers it.
  assert locks["2027-01-15"] == PeriodLockForDate(PeriodStatusForDate(period_id=None, status="open", lock_date=None), None)


async def test_fails_closed_for_every_date_when_the_company_lock_date_cannot_be_read(
  session: AsyncSession, reads: list[Any], refuse: Callable[[str, str], None]
) -> None:
  b = await books(session)
  await b.year(2026)
  reads.clear()
  refuse("company_settings", "PGRST301 JWT expired")
  locks = await resolve_period_locks_for_dates(session, b.company, ["2026-10-05", "2026-11-03"])
  assert locks == {day: PeriodLockForDate(UNREAD, None) for day in ("2026-10-05", "2026-11-03")}
  assert reads == []


async def test_fails_closed_when_the_years_cannot_be_read_except_behind_the_company_lock_date_which_locks_on_its_own(
  session: AsyncSession, refuse: Callable[[str, str], None]
) -> None:
  b = await books(session)
  await b.year(2026)
  await b.lock_through("2026-10-31")
  refuse("fiscal_periods", "statement timeout")
  locks = await resolve_period_locks_for_dates(session, b.company, ["2026-10-05", "2026-11-03"])
  assert locks["2026-10-05"] == PeriodLockForDate(PeriodStatusForDate(period_id=None, status="locked", lock_date="2026-10-31"), "company_lock_date")
  assert locks["2026-11-03"].status == UNREAD


async def test_fails_closed_for_a_date_two_years_cover_as_the_single_read_does_on_its_multiple_rows_error(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
  b = await books(session)
  await b.year(2026)
  await b.lock_through(None)
  real = period_status._rows

  async def twice(session_: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    rows, failed = await real(session_, sql, params)
    return (rows * 2 if "FROM fiscal_periods" in sql else rows), failed

  monkeypatch.setattr(period_status, "_rows", twice)
  locks = await resolve_period_locks_for_dates(session, b.company, ["2026-06-01"])
  assert locks["2026-06-01"].status == UNREAD
  assert (await resolve_period_lock_for_date(session, b.company, "2026-06-01")).status == UNREAD


@pytest.mark.parametrize(
  ("lock_through", "year", "day", "expected"),
  [
    (None, {}, "2026-03-01", ("open", None)),
    ("2026-06-30", {}, "2026-03-01", ("locked", "company_lock_date")),
    ("2026-06-30", {}, "2026-07-01", ("open", None)),
    (None, {"locked_at": LOCKED_AT}, "2026-03-01", ("locked", "fiscal_period")),
    (None, {"is_closed": True}, "2026-03-01", ("closed", "fiscal_period")),
    (None, None, "2026-03-01", ("open", None)),
  ],
  ids=["open", "behind the lock date", "after the lock date", "locked year", "closed year", "no year"],
)
async def test_answers_each_date_as_the_single_read_answers_it(
  session: AsyncSession, lock_through: str | None, year: dict[str, Any] | None, day: str, expected: tuple[str, str | None]
) -> None:
  b = await books(session)
  if year is not None:
    await b.year(2026, **year)
  await b.lock_through(lock_through)
  single = await resolve_period_lock_for_date(session, b.company, day)
  assert (single.status.status, single.layer) == expected
  assert await resolve_period_locks_for_dates(session, b.company, [day]) == {day: single}
