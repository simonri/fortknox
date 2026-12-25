"""Ports of src/lib/deadlines/__tests__/days-until-deadline.test.ts, update-deadline-statuses.test.ts,
complete-tax-deadline.test.ts, open.test.ts and src/lib/tax/__tests__/annual-report-deadlines.test.ts."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from api.common.logger import LogRecord, create_test_logger
from api.deadlines.complete_tax_deadline import complete_tax_deadline
from api.deadlines.open import OPEN_DEADLINES_SQL, is_open_deadline
from api.deadlines.status_engine import days_until_deadline, get_deadlines_needing_attention, update_deadline_statuses
from api.models.user import User
from api.tax.annual_report_deadlines import (
  ANNUAL_MEETING_MONTHS,
  BOLAGSVERKET_FILING_MONTHS,
  YearEndLimit,
  deadline_after_year_end,
  last_day_months_after_year_end,
)
from api.tax.calendar import is_deadline_overdue
from api.tests.tax.conftest import Clock, Database, utc
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestDaysUntilDeadline:
  def test_counts_calendar_days_across_the_autumn_dst_change(self) -> None:
    now = utc("2026-10-12T08:00:00Z")
    assert days_until_deadline("2026-10-26", now) == 14
    assert days_until_deadline("2026-10-27", now) == 15

  def test_counts_calendar_days_across_the_spring_dst_change(self) -> None:
    assert days_until_deadline("2026-04-03", utc("2026-03-20T08:00:00Z")) == 14

  def test_uses_the_swedish_calendar_day(self) -> None:
    """23:30 UTC on the 11th is already the 12th in Stockholm."""
    now = utc("2026-10-11T23:30:00Z")
    assert days_until_deadline("2026-10-12", now) == 0
    assert days_until_deadline("2026-10-11", now) == -1

  def test_accepts_a_timestamp_shaped_due_date_by_its_date_part(self) -> None:
    assert days_until_deadline("2026-10-19T00:00:00Z", utc("2026-10-12T08:00:00Z")) == 7


@pytest.mark.asyncio
class TestUpdateDeadlineStatuses:
  @pytest.mark.parametrize(
    ("instant", "yesterday", "today", "threshold", "beyond"),
    [
      ("2026-07-01T23:30:00Z", "2026-07-01", "2026-07-02", "2026-07-16", "2026-07-17"),
      ("2026-01-15T23:30:00Z", "2026-01-15", "2026-01-16", "2026-01-30", "2026-01-31"),
    ],
    ids=["summer", "winter"],
  )
  async def test_the_bounds_are_swedish_calendar_days(
    self, session: AsyncSession, db: Database, company: UUID, instant: str, yesterday: str, today: str, threshold: str, beyond: str
  ) -> None:
    ids = {day: await db.deadline(company, due_date=day) for day in (yesterday, today, threshold, beyond)}

    result = await update_deadline_statuses(session, utc(instant))

    assert (result.updated, result.newly_overdue, result.newly_action_needed) == (3, 1, 2)
    statuses = {row["id"]: row["status"] for row in await db.rows("deadlines", company, "id::text AS id, status")}
    assert [statuses[ids[day]] for day in (yesterday, today, threshold, beyond)] == ["overdue", "action_needed", "action_needed", "upcoming"]

  async def test_leaves_finished_dismissed_and_reported_rows_alone(self, session: AsyncSession, db: Database, company: UUID) -> None:
    await db.deadline(company, due_date="2026-06-01", is_completed=True)
    await db.deadline(company, due_date="2026-06-01", dismissed_at="2026-05-01T00:00:00Z")
    await db.deadline(company, due_date="2026-06-01", status="submitted")
    await db.deadline(company, due_date="2026-07-05", status="in_progress")
    assert (await update_deadline_statuses(session, utc("2026-07-01T10:00:00Z"))).updated == 0

  async def test_raises_when_the_overdue_update_fails_after_still_trying_the_action_needed_one(
    self, session: AsyncSession, db: Database, company: UUID, broken_statement: Callable[[str], None]
  ) -> None:
    due = await db.deadline(company, due_date="2026-07-05")
    broken_statement("status = 'overdue'")
    with pytest.raises(RuntimeError) as raised:
      await update_deadline_statuses(session, utc("2026-07-01T10:00:00Z"))
    assert str(raised.value) == "Deadline status update failed (overdue: division by zero); 1 deadlines were updated"
    row = await db.one("deadlines", due)
    assert row is not None and row["status"] == "action_needed"

  async def test_raises_when_the_action_needed_update_fails(self, session: AsyncSession, company: UUID, broken_statement: Callable[[str], None]) -> None:
    broken_statement("SET status = 'action_needed'")
    with pytest.raises(RuntimeError, match="action_needed: division by zero"):
      await update_deadline_statuses(session, utc("2026-07-01T10:00:00Z"))


@pytest.mark.asyncio
class TestCompleteTaxDeadline:
  async def test_completes_matching_open_deadlines_and_returns_the_count(self, session: AsyncSession, db: Database, user: User, company: UUID) -> None:
    filed = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    other_period = await db.system_deadline(company, "moms_monthly", "2026-11", "2027-01-12")
    other_company = await make_company(session, user, name="Annat AB", active=False)
    foreign = await db.system_deadline(other_company, "moms_monthly", "2026-10", "2026-12-14")

    assert await complete_tax_deadline(session, company, ["moms_monthly", "moms_quarterly"], "2026-10", "submitted") == 1

    row = await db.one("deadlines", filed)
    assert row is not None and row["is_completed"] and row["status"] == "submitted"
    assert row["completed_at"] == row["status_changed_at"]
    for untouched in (other_period, foreign):
      row = await db.one("deadlines", untouched)
      assert row is not None and not row["is_completed"] and row["status"] == "upcoming"

  async def test_the_quarterly_period_string_matches_the_generator_format(self, session: AsyncSession, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "moms_quarterly", "2026-Q2", "2026-08-17")
    assert await complete_tax_deadline(session, company, ["moms_monthly", "moms_quarterly"], "2026-Q2", "confirmed") == 1

  async def test_is_a_no_op_returning_0_when_nothing_matches(self, session: AsyncSession, db: Database, company: UUID) -> None:
    done = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14", is_completed=True, completed_at="2026-11-01T08:00:00Z")
    assert await complete_tax_deadline(session, company, ["moms_monthly"], "2026-10", "confirmed") == 0
    row = await db.one("deadlines", done)
    assert row is not None and row["completed_at"] == utc("2026-11-01T08:00:00Z")

  async def test_swallows_database_errors_logs_and_returns_0(
    self, session: AsyncSession, company: UUID, broken_statement: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    broken_statement("UPDATE deadlines")
    logged: list[LogRecord] = []
    monkeypatch.setattr("api.deadlines.complete_tax_deadline.log", create_test_logger("complete-tax-deadline", logged))
    assert await complete_tax_deadline(session, company, ["moms_monthly"], "2026-10", "submitted") == 0
    [entry] = logged
    assert (entry["level"], entry["msg"]) == ("error", "Failed to auto-complete tax deadline")
    assert "division by zero" in str(entry)


class TestAnOpenDeadline:
  @pytest.mark.asyncio
  async def test_narrows_a_query_to_rows_that_are_neither_completed_nor_dismissed(self, session: AsyncSession, db: Database, company: UUID) -> None:
    open_ = await db.deadline(company)
    await db.deadline(company, is_completed=True)
    await db.deadline(company, dismissed_at="2026-11-01T00:00:00Z")
    rows = (await session.execute(text(f"SELECT id::text FROM deadlines WHERE company_id = :c AND {OPEN_DEADLINES_SQL}"), {"c": company})).scalars()
    assert list(rows) == [open_]

  @pytest.mark.parametrize(
    ("row", "expected"),
    [
      ({"is_completed": False, "dismissed_at": None}, True),
      ({"is_completed": False}, True),
      ({"is_completed": True, "dismissed_at": None}, False),
      ({"is_completed": False, "dismissed_at": "2026-05-01T00:00:00Z"}, False),
    ],
  )
  def test_the_same_rule_for_a_row_in_memory(self, row: dict[str, Any], expected: bool) -> None:
    assert is_open_deadline(row) is expected

  def test_never_calls_a_completed_or_dismissed_deadline_overdue(self, clock: Clock) -> None:
    past = {"due_date": "2026-01-01", "status": "overdue", "is_completed": False, "dismissed_at": None}
    assert is_deadline_overdue(past) is True
    assert is_deadline_overdue({**past, "is_completed": True}) is False
    assert is_deadline_overdue({**past, "dismissed_at": "2026-02-01T00:00:00Z"}) is False
    assert is_deadline_overdue({**past, "due_date": "2026-11-17"}) is False

  @pytest.mark.asyncio
  async def test_the_attention_list_reads_through_the_same_rule(self, session: AsyncSession, db: Database, company: UUID) -> None:
    late = await db.deadline(company, due_date="2026-11-01", status="overdue")
    soon = await db.deadline(company, due_date="2026-11-20", status="action_needed")
    await db.deadline(company, status="overdue", is_completed=True)
    await db.deadline(company, status="overdue", dismissed_at="2026-11-01T00:00:00Z")
    await db.deadline(company, status="upcoming")
    attention = await get_deadlines_needing_attention(session, company)
    assert ([row["id"] for row in attention.overdue], [row["id"] for row in attention.action_needed]) == ([late], [soon])


class TestAnnualReportDeadlines:
  def test_puts_the_stamma_six_months_and_bolagsverket_seven_months_after_a_calendar_year(self) -> None:
    assert deadline_after_year_end("2025-12-31", ANNUAL_MEETING_MONTHS) == "2026-06-30"
    assert deadline_after_year_end("2025-12-31", BOLAGSVERKET_FILING_MONTHS) == "2026-07-31"

  def test_takes_the_last_day_of_the_month_for_a_brutet_ar(self) -> None:
    assert deadline_after_year_end("2026-06-30", ANNUAL_MEETING_MONTHS) == "2026-12-31"
    assert deadline_after_year_end("2026-06-30", BOLAGSVERKET_FILING_MONTHS) == "2027-01-31"
    assert deadline_after_year_end("2025-08-31", ANNUAL_MEETING_MONTHS) == "2026-02-28"
    assert deadline_after_year_end("2027-08-31", ANNUAL_MEETING_MONTHS) == "2028-02-29"

  def test_answers_the_calendar_its_month_0_to_11(self) -> None:
    assert last_day_months_after_year_end(2025, 12, 7) == YearEndLimit(year=2026, month0=6, day=31)
