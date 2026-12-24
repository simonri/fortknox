"""Port of src/lib/salary/__tests__/deviation-period.test.ts (26 cases): the deviation window of a salary run, its
company default, the explicit-window validator and the overlap guard. The TS fed the async half a mocked query
chain; here it reads real company_settings and salary_runs rows (a failed read is the table renamed away)."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.deviation_period import (
  DateWindow,
  SalaryDeviationPeriodError,
  assert_no_deviation_overlap,
  default_deviation_window,
  has_custom_deviation_window,
  month_window,
  previous_month,
  resolve_deviation_window_for_new_run,
  run_deviation_window,
  validate_explicit_window,
)
from api.tests.salary.conftest import insert_run, rename_table
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestMonthWindowPreviousMonthDefaultDeviationWindow:
  def test_spans_a_whole_calendar_month_february_included(self) -> None:
    assert month_window(2026, 2) == DateWindow("2026-02-01", "2026-02-28")
    assert month_window(2028, 2) == DateWindow("2028-02-01", "2028-02-29")
    assert month_window(2026, 12) == DateWindow("2026-12-01", "2026-12-31")

  def test_rolls_january_back_into_december_of_the_previous_year(self) -> None:
    assert previous_month(2026, 1) == (2025, 12)
    assert previous_month(2026, 9) == (2026, 8)

  def test_same_month_reads_the_pay_month_previous_month_the_month_before(self) -> None:
    assert default_deviation_window(2026, 9, "same_month") == DateWindow("2026-09-01", "2026-09-30")
    assert default_deviation_window(2026, 9, "previous_month") == DateWindow("2026-08-01", "2026-08-31")
    assert default_deviation_window(2026, 1, "previous_month") == DateWindow("2025-12-01", "2025-12-31")


class TestRunDeviationWindowHasCustomDeviationWindow:
  def test_falls_back_to_the_pay_month_for_runs_created_before_the_columns_existed(self) -> None:
    run = {"period_year": 2026, "period_month": 9, "deviation_period_start": None, "deviation_period_end": None}
    assert run_deviation_window(run) == DateWindow("2026-09-01", "2026-09-30")
    assert has_custom_deviation_window(run) is False

  def test_uses_the_stored_window_when_present(self) -> None:
    run = {"period_year": 2026, "period_month": 9, "deviation_period_start": "2026-08-01", "deviation_period_end": "2026-08-31"}
    assert run_deviation_window(run) == DateWindow("2026-08-01", "2026-08-31")
    assert has_custom_deviation_window(run) is True

  def test_a_stored_window_equal_to_the_pay_month_is_not_custom(self) -> None:
    assert (
      has_custom_deviation_window({"period_year": 2026, "period_month": 9, "deviation_period_start": "2026-09-01", "deviation_period_end": "2026-09-30"})
      is False
    )


class TestValidateExplicitWindow:
  def test_accepts_a_proper_window(self) -> None:
    assert validate_explicit_window("2026-08-01", "2026-08-31") == DateWindow("2026-08-01", "2026-08-31")

  @pytest.mark.parametrize(
    ("start", "end"),
    [
      pytest.param("2026-08-01", None, id="one bound only"),
      pytest.param("01/08/2026", "2026-08-31", id="non-ISO"),
      pytest.param("2026-08-31", "2026-08-01", id="inverted"),
      pytest.param("2026-06-01", "2026-08-31", id="over two months"),
      pytest.param("2026-02-30", "2026-03-01", id="not a real date"),
      pytest.param("2026-02-30", "2026-03-31", id="an overflowed day that Date.parse would normalise"),
      pytest.param("2026-04-01", "2026-04-31", id="an overflowed end day"),
    ],
  )
  def test_rejects_with_salary_run_deviation_period_invalid(self, start: Any, end: Any) -> None:
    with pytest.raises(SalaryDeviationPeriodError) as caught:
      validate_explicit_window(start, end)
    assert caught.value.code == "SALARY_RUN_DEVIATION_PERIOD_INVALID"


async def _setting(session: AsyncSession, company: UUID, value: str) -> None:
  await session.execute(text("UPDATE company_settings SET salary_deviation_period = :v WHERE company_id = :c"), {"v": value, "c": company})


@pytest.mark.asyncio
class TestResolveDeviationWindowForNewRun:
  async def test_reads_the_company_setting_when_no_explicit_dates_are_passed(self, session: AsyncSession, company: UUID) -> None:
    await _setting(session, company, "previous_month")
    resolved = await resolve_deviation_window_for_new_run(session, company, period_year=2026, period_month=9)
    assert (resolved.window, resolved.source, resolved.setting) == (DateWindow("2026-08-01", "2026-08-31"), "setting", "previous_month")

  async def test_treats_a_missing_settings_row_as_same_month(self, session: AsyncSession, user: User) -> None:
    fresh = await make_company(session, user)
    resolved = await resolve_deviation_window_for_new_run(session, fresh, period_year=2026, period_month=9)
    assert resolved.window == DateWindow("2026-09-01", "2026-09-30")
    assert resolved.setting == "same_month"

  async def test_explicit_dates_win_over_the_setting(self, session: AsyncSession, company: UUID) -> None:
    await _setting(session, company, "previous_month")
    resolved = await resolve_deviation_window_for_new_run(
      session, company, period_year=2026, period_month=9, explicit_start="2026-08-16", explicit_end="2026-09-15"
    )
    assert (resolved.window, resolved.source, resolved.setting) == (DateWindow("2026-08-16", "2026-09-15"), "explicit", "previous_month")

  async def test_one_explicit_date_without_the_other_is_an_error_not_a_silent_default(self, session: AsyncSession, user: User) -> None:
    fresh = await make_company(session, user)
    with pytest.raises(SalaryDeviationPeriodError) as caught:
      await resolve_deviation_window_for_new_run(session, fresh, period_year=2026, period_month=9, explicit_start="2026-08-01")
    assert caught.value.code == "SALARY_RUN_DEVIATION_PERIOD_INVALID"

  async def test_surfaces_a_settings_read_failure(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "company_settings")
    with pytest.raises(RuntimeError, match="Failed to load salary settings"):
      await resolve_deviation_window_for_new_run(session, company, period_year=2026, period_month=9)


@pytest.mark.asyncio
class TestResolveDeviationWindowForNewRunNoDaysBetweenTwoRuns:
  async def _october(
    self, session: AsyncSession, company: UUID, user: User, start: str | None = "2026-09-01", end: str | None = "2026-09-30", **values: Any
  ) -> UUID:
    """October's run, which read September unless told otherwise."""
    return await insert_run(
      session,
      company,
      user.id,
      period_month=10,
      deviation_period_start=date.fromisoformat(start) if start else None,
      deviation_period_end=date.fromisoformat(end) if end else None,
      **values,
    )

  async def _november(self, session: AsyncSession, company: UUID) -> DateWindow:
    return (await resolve_deviation_window_for_new_run(session, company, period_year=2026, period_month=11)).window

  async def test_after_a_switch_to_same_month_november_also_reads_october(self, session: AsyncSession, user: User, company: UUID) -> None:
    # Which October's run left unread.
    await _setting(session, company, "same_month")
    await self._october(session, company, user)
    resolved = await resolve_deviation_window_for_new_run(session, company, period_year=2026, period_month=11)
    assert (resolved.window, resolved.source, resolved.setting) == (DateWindow("2026-10-01", "2026-11-30"), "setting", "same_month")

  @pytest.mark.parametrize(
    ("setting", "start", "end", "window"),
    [
      pytest.param("same_month", "2026-10-01", "2026-10-31", DateWindow("2026-11-01", "2026-11-30"), id="same_month"),
      pytest.param("previous_month", "2026-09-01", "2026-09-30", DateWindow("2026-10-01", "2026-10-31"), id="previous_month"),
      pytest.param("same_month", None, None, DateWindow("2026-11-01", "2026-11-30"), id="legacy run without columns"),
    ],
  )
  async def test_a_run_that_follows_on_from_the_month_before_keeps_the_settings_window(
    self, session: AsyncSession, user: User, company: UUID, setting: str, start: str | None, end: str | None, window: DateWindow
  ) -> None:
    await _setting(session, company, setting)
    await self._october(session, company, user, start, end)
    assert await self._november(session, company) == window

  async def test_a_window_that_would_overlap_the_month_before_is_left_to_the_overlap_guard(self, session: AsyncSession, user: User, company: UUID) -> None:
    await _setting(session, company, "previous_month")
    await self._october(session, company, user, "2026-10-01", "2026-10-31")
    assert await self._november(session, company) == DateWindow("2026-10-01", "2026-10-31")

  async def test_without_a_run_for_the_month_before_or_with_explicit_dates_the_window_is_as_asked(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await _setting(session, company, "same_month")
    assert await self._november(session, company) == DateWindow("2026-11-01", "2026-11-30")

    await self._october(session, company, user)
    resolved = await resolve_deviation_window_for_new_run(
      session, company, period_year=2026, period_month=11, explicit_start="2026-11-01", explicit_end="2026-11-30"
    )
    assert resolved.window == DateWindow("2026-11-01", "2026-11-30")

  async def test_keeps_the_settings_window_when_closing_the_gap_would_pass_two_months(self, session: AsyncSession, user: User, company: UUID) -> None:
    await _setting(session, company, "same_month")
    await self._october(session, company, user, "2026-08-01", "2026-08-31")
    assert await self._november(session, company) == DateWindow("2026-11-01", "2026-11-30")

  async def test_reads_only_this_companys_run_of_the_month_before_across_the_new_year_too(self, session: AsyncSession, user: User, company: UUID) -> None:
    await _setting(session, company, "same_month")
    december = {"period_month": 12, "deviation_period_start": date(2026, 11, 1)}
    await insert_run(session, company, user.id, deviation_period_end=date(2026, 11, 30), **december)
    # Neither another company's December nor this company's December the year after moves the edge.
    other = await make_company(session, user, active=False)
    await insert_run(session, other, user.id, deviation_period_end=date(2026, 12, 15), **december)
    await insert_run(session, company, user.id, period_year=2027, deviation_period_end=date(2026, 12, 20), **december)
    resolved = await resolve_deviation_window_for_new_run(session, company, period_year=2027, period_month=1)
    # December read November; January also reads December: 62 days, the cap.
    assert resolved.window == DateWindow("2026-12-01", "2027-01-31")

  async def test_takes_the_latest_end_over_an_original_and_its_correction(self, session: AsyncSession, user: User, company: UUID) -> None:
    await _setting(session, company, "same_month")
    original = await self._october(session, company, user, status="corrected")
    await self._october(session, company, user, "2026-09-01", "2026-10-15", is_correction=True, corrects_run_id=original)
    assert await self._november(session, company) == DateWindow("2026-10-16", "2026-11-30")

  async def test_surfaces_a_failed_read_of_the_previous_run(self, session: AsyncSession, company: UUID) -> None:
    await _setting(session, company, "same_month")
    await rename_table(session, "salary_runs")
    with pytest.raises(RuntimeError, match="Failed to load the previous salary run"):
      await self._november(session, company)


@pytest.mark.asyncio
class TestAssertNoDeviationOverlap:
  async def _august_legacy_run(self, session: AsyncSession, company: UUID, user: User, **values: Any) -> UUID:
    return await insert_run(session, company, user.id, period_month=8, **values)

  async def test_passes_when_no_run_reads_the_same_days(self, session: AsyncSession, user: User, company: UUID) -> None:
    await self._august_legacy_run(session, company, user)
    assert await assert_no_deviation_overlap(session, company, DateWindow("2026-09-01", "2026-09-30")) is None

  async def test_refuses_a_september_run_under_previous_month_when_august_was_already_read(self, session: AsyncSession, user: User, company: UUID) -> None:
    # The mid-stream switch.
    august = await self._august_legacy_run(session, company, user)
    with pytest.raises(SalaryDeviationPeriodError) as caught:
      await assert_no_deviation_overlap(session, company, DateWindow("2026-08-01", "2026-08-31"))
    assert caught.value.code == "SALARY_RUN_DEVIATION_PERIOD_OVERLAP"
    assert caught.value.details["conflicting_run_id"] == str(august)
    assert caught.value.details["conflicting_window_start"] == "2026-08-01"
    assert caught.value.details["conflicting_window_end"] == "2026-08-31"

  async def test_a_correction_run_keeps_blocking_a_third_run_only_the_corrected_original_is_skipped(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # After August is corrected: the original is status 'corrected' (the query excludes it), the correction run is
    # what the guard must see.
    original = await self._august_legacy_run(session, company, user, status="corrected")
    correction = await self._august_legacy_run(session, company, user, is_correction=True, corrects_run_id=original)
    with pytest.raises(SalaryDeviationPeriodError) as caught:
      await assert_no_deviation_overlap(session, company, DateWindow("2026-08-01", "2026-08-31"))
    assert caught.value.code == "SALARY_RUN_DEVIATION_PERIOD_OVERLAP"
    assert caught.value.details["conflicting_run_id"] == str(correction)

  async def test_a_single_shared_day_is_an_overlap(self, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_run(session, company, user.id, period_month=9, deviation_period_start=date(2026, 8, 16), deviation_period_end=date(2026, 9, 15))
    with pytest.raises(SalaryDeviationPeriodError) as caught:
      await assert_no_deviation_overlap(session, company, DateWindow("2026-09-15", "2026-10-14"))
    assert caught.value.code == "SALARY_RUN_DEVIATION_PERIOD_OVERLAP"
    assert await assert_no_deviation_overlap(session, company, DateWindow("2026-09-16", "2026-10-15")) is None

  async def test_surfaces_a_query_failure_instead_of_silently_allowing_the_run(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    with pytest.raises(RuntimeError, match="Failed to check deviation period overlap"):
      await assert_no_deviation_overlap(session, company, DateWindow("2026-09-01", "2026-09-30"))
