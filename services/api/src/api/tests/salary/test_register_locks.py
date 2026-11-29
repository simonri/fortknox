"""Port of src/lib/salary/__tests__/register-locks.test.ts (17 cases): which salary runs lock the absence and
worked-days registers, and for which dates.

The rule: a run in review, approved, paid or booked locks every date of its deviation window (stored bounds, or the
pay month for a legacy NULL window). Draft runs and corrected originals never lock.

The TS queued Supabase results; here every case runs on real salary_runs rows. "Never queries" is the table renamed
away with the answer still coming back; the query's filters are asserted by rows that must not reach the rule (another
company's run, a draft); a failed read is a temp view shadowing salary_runs that raises 'boom'.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.register_locks import (
  REGISTER_LOCKING_RUN_STATUSES,
  assert_register_dates_unlocked,
  assert_register_range_unlocked,
  find_run_locking_dates,
  find_run_locking_range,
)
from api.tests.salary.conftest import insert_run, rename_table
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def review_legacy_september(session: AsyncSession, company: UUID, user: User, **values: Any) -> str:
  """September pay month, calculated, created before the window columns existed."""
  return str(await insert_run(session, company, user.id, period_month=9, **{"status": "review", **values}))


async def booked_october_reads_september(session: AsyncSession, company: UUID, user: User) -> str:
  """October pay month, booked, reading September ("previous_month")."""
  return str(
    await insert_run(
      session, company, user.id, period_month=10, status="booked", deviation_period_start=date(2026, 9, 1), deviation_period_end=date(2026, 9, 30)
    )
  )


async def fail_reads(session: AsyncSession, table: str, message: str = "boom") -> None:
  """Every read of `table` raises `message` (Accounted's queued `{ data: null, error: { message } }`): a temp view of
  the same name, found first on the search path, over a function that raises."""
  await session.execute(
    text(f"CREATE FUNCTION pg_temp.fail_{table}() RETURNS SETOF public.{table} LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'; END $$")
  )
  await session.execute(text(f"CREATE TEMP VIEW {table} AS SELECT * FROM pg_temp.fail_{table}()"))


@pytest.mark.asyncio
class TestFindRunLockingDates:
  async def test_reports_no_lock_when_the_company_has_no_locking_runs(self, session: AsyncSession, company: UUID) -> None:
    assert await find_run_locking_dates(session, company, ["2026-09-15"]) == {"ok": True, "lock": None}

  async def test_never_queries_for_an_empty_date_list(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    assert await find_run_locking_dates(session, company, []) == {"ok": True, "lock": None}

  async def test_loads_only_review_approved_paid_booked_runs_of_the_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    assert REGISTER_LOCKING_RUN_STATUSES == ("review", "approved", "paid", "booked")
    other = await make_company(session, user)
    await review_legacy_september(session, other, user)
    assert await find_run_locking_dates(session, company, ["2026-09-15"]) == {"ok": True, "lock": None}
    for month, status in zip((6, 7, 8, 9), REGISTER_LOCKING_RUN_STATUSES, strict=True):
      run_id = str(await insert_run(session, company, user.id, period_month=month, status=status))
      result = await find_run_locking_dates(session, company, [f"2026-{month:02d}-15"])
      assert result["ok"] and result["lock"]["salary_run_id"] == run_id
      assert result["lock"]["status"] == status

  async def test_draft_only_runs_never_lock_even_when_a_draft_row_reaches_the_rule(self, session: AsyncSession, user: User, company: UUID) -> None:
    await review_legacy_september(session, company, user, status="draft")
    assert await find_run_locking_dates(session, company, ["2026-09-15"]) == {"ok": True, "lock": None}

  async def test_a_review_run_with_a_legacy_null_window_locks_its_pay_month(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_sep = await review_legacy_september(session, company, user)
    result = await find_run_locking_dates(session, company, ["2026-08-31", "2026-09-01", "2026-09-15", "2026-09-30", "2026-10-01"])
    assert result == {
      "ok": True,
      "lock": {
        "salary_run_id": run_sep,
        "status": "review",
        "period_year": 2026,
        "period_month": 9,
        "deviation_period_start": "2026-09-01",
        "deviation_period_end": "2026-09-30",
        "locked_dates": ["2026-09-01", "2026-09-15", "2026-09-30"],
      },
    }

  async def test_a_booked_run_with_a_stored_previous_month_window_locks_those_dates_and_not_the_pay_month(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_oct = await booked_october_reads_september(session, company, user)
    september = await find_run_locking_dates(session, company, ["2026-09-10", "2026-10-10"])
    assert september["ok"]
    lock = september["lock"]
    assert lock["salary_run_id"] == run_oct
    assert lock["status"] == "booked"
    assert lock["deviation_period_start"] == "2026-09-01"
    assert lock["deviation_period_end"] == "2026-09-30"
    assert lock["locked_dates"] == ["2026-09-10"]

    assert await find_run_locking_dates(session, company, ["2026-10-10"]) == {"ok": True, "lock": None}

  async def test_ignores_a_corrected_original_its_correction_run_is_what_locks(self, session: AsyncSession, user: User, company: UUID) -> None:
    original = await review_legacy_september(session, company, user, status="corrected")
    assert await find_run_locking_dates(session, company, ["2026-09-15"]) == {"ok": True, "lock": None}

    correction = await review_legacy_september(session, company, user, status="booked", is_correction=True, corrects_run_id=UUID(original))
    result = await find_run_locking_dates(session, company, ["2026-09-15"])
    assert result["ok"]
    assert result["lock"]["salary_run_id"] == correction
    assert result["lock"]["status"] == "booked"

  async def test_names_the_earliest_locking_run_when_several_read_the_dates(self, session: AsyncSession, user: User, company: UUID) -> None:
    await booked_october_reads_september(session, company, user)
    run_sep = await review_legacy_september(session, company, user)
    result = await find_run_locking_dates(session, company, ["2026-09-15"])
    assert result["ok"] and result["lock"]["salary_run_id"] == run_sep

  async def test_dedupes_and_sorts_the_locked_dates(self, session: AsyncSession, user: User, company: UUID) -> None:
    await review_legacy_september(session, company, user)
    result = await find_run_locking_dates(session, company, ["2026-09-20", "2026-09-03", "2026-09-20"])
    assert result["ok"] and result["lock"]["locked_dates"] == ["2026-09-03", "2026-09-20"]

  async def test_surfaces_a_query_failure_as_internal_error_instead_of_silently_allowing_the_write(self, session: AsyncSession, company: UUID) -> None:
    await fail_reads(session, "salary_runs")
    result = await find_run_locking_dates(session, company, ["2026-09-15"])
    assert result == {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": "boom"}}


@pytest.mark.asyncio
class TestFindRunLockingRange:
  async def test_locks_a_range_delete_that_overlaps_a_window_expanding_only_the_overlap(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_sep = await review_legacy_september(session, company, user)
    result = await find_run_locking_range(session, company, "2026-09-25", "2026-10-05")
    assert result["ok"]
    assert result["lock"]["salary_run_id"] == run_sep
    assert result["lock"]["locked_dates"] == ["2026-09-25", "2026-09-26", "2026-09-27", "2026-09-28", "2026-09-29", "2026-09-30"]

  async def test_a_range_wholly_inside_the_window_locks_every_day_of_the_range(self, session: AsyncSession, user: User, company: UUID) -> None:
    await booked_october_reads_september(session, company, user)
    result = await find_run_locking_range(session, company, "2026-09-02", "2026-09-04")
    assert result["ok"] and result["lock"]["locked_dates"] == ["2026-09-02", "2026-09-03", "2026-09-04"]

  async def test_passes_a_range_that_misses_every_window(self, session: AsyncSession, user: User, company: UUID) -> None:
    await review_legacy_september(session, company, user)
    await booked_october_reads_september(session, company, user)
    assert await find_run_locking_range(session, company, "2026-10-01", "2026-10-31") == {"ok": True, "lock": None}


@pytest.mark.asyncio
class TestAssertRegisterUnlocked:
  async def test_shapes_a_lock_as_the_salary_register_dates_locked_by_run_failure_with_the_run_in_details(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_sep = await review_legacy_september(session, company, user)
    failure = await assert_register_dates_unlocked(session, company, ["2026-09-15"])
    assert failure == {
      "ok": False,
      "code": "SALARY_REGISTER_DATES_LOCKED_BY_RUN",
      "details": {
        "salary_run_id": run_sep,
        "status": "review",
        "period_year": 2026,
        "period_month": 9,
        "deviation_period_start": "2026-09-01",
        "deviation_period_end": "2026-09-30",
        "locked_dates": ["2026-09-15"],
      },
    }

  async def test_returns_none_when_nothing_locks(self, session: AsyncSession, company: UUID) -> None:
    assert await assert_register_dates_unlocked(session, company, ["2026-09-15"]) is None
    assert await assert_register_range_unlocked(session, company, "2026-09-01", "2026-09-30") is None

  async def test_locks_a_range_delete_inside_a_locked_window(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_oct = await booked_october_reads_september(session, company, user)
    failure = await assert_register_range_unlocked(session, company, "2026-09-10", "2026-09-11")
    assert failure is not None
    assert failure["ok"] is False
    assert failure["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert failure["details"]["salary_run_id"] == run_oct
    assert failure["details"]["status"] == "booked"
    assert failure["details"]["locked_dates"] == ["2026-09-10", "2026-09-11"]

  async def test_passes_a_lookup_failure_through_as_internal_error(self, session: AsyncSession, company: UUID) -> None:
    await fail_reads(session, "salary_runs")
    failure = await assert_register_range_unlocked(session, company, "2026-09-01", "2026-09-30")
    assert failure == {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": "boom"}}
