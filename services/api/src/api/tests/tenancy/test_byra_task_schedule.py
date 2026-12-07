"""Port of src/lib/byra/tasks/__tests__/schedule.test.ts (7 cases), plus the reports calendar helpers copied ahead
for it (api.reports.forecast_calendar, pinned to src/lib/forecast/calendar.ts)."""

from typing import Any

from api.reports.forecast_calendar import add_months, day_in_month, iso_week_label, iso_weekday, month_of, start_of_iso_week
from api.teams.tasks.schedule import due_dates_between, falls_due_on, same_schedule, schedule_for


def weekly(weekday: int | None, **extra: Any) -> dict[str, Any]:
  return {"cadence": "weekly", "weekday": weekday, "month_day": None, "starts_on": "2026-01-01", "ended_on": None, **extra}


def monthly(month_day: int | None, **extra: Any) -> dict[str, Any]:
  return {"cadence": "monthly", "weekday": None, "month_day": month_day, "starts_on": "2026-01-01", "ended_on": None, **extra}


class TestDueDatesBetween:
  def test_a_weekly_task_falls_due_on_its_weekday_every_week(self) -> None:
    # Week 48 of 2026: Monday 23 November to Sunday 29 November; Thursday is the 26th.
    assert due_dates_between(weekly(4), "2026-11-23", "2026-11-29") == ["2026-11-26"]
    assert due_dates_between(weekly(1), "2026-11-23", "2026-12-13") == ["2026-11-23", "2026-11-30", "2026-12-07"]
    assert due_dates_between(weekly(7), "2026-11-23", "2026-11-29") == ["2026-11-29"]

  def test_a_monthly_task_falls_due_on_its_day_and_on_the_last_day_of_a_shorter_month(self) -> None:
    assert due_dates_between(monthly(15), "2026-11-01", "2027-01-31") == ["2026-11-15", "2026-12-15", "2027-01-15"]
    assert due_dates_between(monthly(31), "2026-01-01", "2026-04-30") == ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30"]
    assert due_dates_between(monthly(30), "2028-02-01", "2028-02-29") == ["2028-02-29"]

  def test_crosses_a_year_boundary(self) -> None:
    assert due_dates_between(weekly(5), "2026-12-28", "2027-01-03") == ["2027-01-01"]
    assert due_dates_between(monthly(1), "2026-12-28", "2027-01-03") == ["2027-01-01"]

  def test_stays_inside_the_days_the_rule_is_in_force(self) -> None:
    rule = weekly(4, starts_on="2026-11-26", ended_on="2026-12-10")
    assert due_dates_between(rule, "2026-11-01", "2026-12-31") == ["2026-11-26", "2026-12-03"]
    # Ended on its own due day: that day is no longer one.
    assert due_dates_between(weekly(4, ended_on="2026-12-03"), "2026-12-01", "2026-12-31") == []
    # Ended the day it started: never in force.
    assert due_dates_between(weekly(4, starts_on="2026-11-26", ended_on="2026-11-26"), "2026-11-01", "2026-12-31") == []

  def test_answers_nothing_for_an_empty_window_or_a_schedule_without_its_day(self) -> None:
    assert due_dates_between(weekly(4), "2026-11-29", "2026-11-23") == []
    assert due_dates_between(weekly(None), "2026-11-23", "2026-11-29") == []
    assert due_dates_between(monthly(None), "2026-11-01", "2026-11-30") == []


class TestFallsDueOn:
  def test_is_true_only_on_a_due_day_in_force(self) -> None:
    assert falls_due_on(weekly(4), "2026-11-26") is True
    assert falls_due_on(weekly(4), "2026-11-27") is False
    assert falls_due_on(monthly(31), "2026-11-30") is True
    assert falls_due_on(monthly(31), "2026-11-29") is False
    assert falls_due_on(weekly(4, starts_on="2026-11-27"), "2026-11-26") is False


class TestSameSchedule:
  def test_compares_the_cadence_and_its_day_only(self) -> None:
    assert same_schedule(weekly(4), weekly(4, starts_on="2026-06-01")) is True
    assert same_schedule(weekly(4), weekly(5)) is False
    assert same_schedule(monthly(15), monthly(16)) is False
    assert same_schedule(weekly(4), monthly(4)) is False

  def test_schedule_for_keeps_only_the_cadences_own_day(self) -> None:
    assert schedule_for("weekly", 4, 15) == {"cadence": "weekly", "weekday": 4, "month_day": None}
    assert schedule_for("monthly", 4, 15) == {"cadence": "monthly", "weekday": None, "month_day": 15}


class TestForecastCalendarCopy:
  """The values src/lib/forecast/calendar.ts answers for the same inputs (Date.UTC arithmetic)."""

  def test_iso_weeks(self) -> None:
    assert [iso_weekday(d) for d in ("2026-11-23", "2026-11-26", "2026-11-29")] == [1, 4, 7]
    assert start_of_iso_week("2026-11-29") == "2026-11-23"
    assert start_of_iso_week("2027-01-01") == "2026-12-28"
    assert iso_week_label("2026-11-23") == "2026-W48"
    assert iso_week_label("2027-01-01") == "2026-W53"
    assert iso_week_label("2027-01-04") == "2027-W01"
    assert iso_week_label("2025-12-29") == "2026-W01"

  def test_months(self) -> None:
    assert month_of("2026-11-26") == "2026-11"
    assert day_in_month("2026-02", 31) == "2026-02-28"
    assert day_in_month("2028-02", 30) == "2028-02-29"
    assert day_in_month("2026-11", 5) == "2026-11-05"
    assert add_months("2026-12", 1) == "2027-01"
    assert add_months("2026-01", -1) == "2025-12"
    assert add_months("2026-05", -17) == "2024-12"
