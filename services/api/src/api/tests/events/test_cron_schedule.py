"""Port of src/lib/cron/__tests__/schedule.test.ts, plus the parity of SCHEDULED_JOBS with the manifest's crons.csv
(Accounted's scheduled-jobs.generated.ts came from vercel.json; Fortknox keeps the list by hand)."""

import csv
from pathlib import Path

import pytest
from api.events.cron.schedule import SCHEDULED_JOBS, missed_after_ms, schedule_period_ms, scheduled_job_for
from api.events.cron.scheduled_jobs import ScheduledJob

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR

CRONS_CSV = Path(__file__).resolve().parents[6] / "docs" / "port" / "manifest" / "crons.csv"


class TestSchedulePeriodMs:
  @pytest.mark.parametrize(
    ("schedule", "period"),
    [
      ("* * * * *", MINUTE),
      ("*/2 * * * *", 2 * MINUTE),
      ("*/15 * * * *", 15 * MINUTE),
      ("2-59/5 * * * *", 5 * MINUTE),
      ("3-59/10 * * * *", 10 * MINUTE),
      ("5,20,35,50 * * * *", 15 * MINUTE),
      ("25 * * * *", HOUR),
      ("30 */2 * * *", 2 * HOUR),
      ("0 6 * * *", DAY),
      ("15 4 * * 1", 7 * DAY),
      ("0 6 1 * *", 31 * DAY),
    ],
  )
  def test_runs_every_period(self, schedule: str, period: int) -> None:
    assert schedule_period_ms(schedule) == period

  def test_is_the_longest_wait_between_two_runs_when_they_are_unevenly_spaced_not_the_average(self) -> None:
    # From 04:00 to the next day's 02:00.
    assert schedule_period_ms("0 2,4 * * *") == 22 * HOUR
    # From Friday to Monday.
    assert schedule_period_ms("0 6 * * 1-5") == 3 * DAY
    # From the 15th to the 1st of a 31-day month.
    assert schedule_period_ms("0 6 1,15 * *") == 17 * DAY
    # 0 and 7 are both Sunday: one run a week.
    assert schedule_period_ms("0 6 * * 0,7") == 7 * DAY

  def test_answers_none_for_a_shape_it_does_not_count_so_nothing_is_called_missed_on_a_guess(self) -> None:
    for schedule in ["0 6 * 1 *", "0 6 1 * 1", "@daily", "0 6 * *", "a * * * *", "70 * * * *", "*/0 * * * *"]:
      assert schedule_period_ms(schedule) is None, schedule

  def test_counts_every_scheduled_job(self) -> None:
    for job in SCHEDULED_JOBS:
      period = schedule_period_ms(job.schedule)
      assert period is not None and period > 0, f"{job.path} ({job.schedule})"


class TestMissedAfterMs:
  def test_gives_a_minute_job_a_quarter_of_an_hour_an_hourly_job_one_more_hour_and_a_daily_job_three(self) -> None:
    assert missed_after_ms("* * * * *") == 16 * MINUTE
    assert missed_after_ms("*/10 * * * *") == 25 * MINUTE
    assert missed_after_ms("0 * * * *") == 2 * HOUR
    assert missed_after_ms("0 6 * * *") == DAY + 3 * HOUR
    assert missed_after_ms("0 6 1 * *") == 31 * DAY + 3 * HOUR

  def test_waits_out_the_longest_gap_of_an_uneven_schedule(self) -> None:
    # Runs at 02:00 and 04:00: not missed in the evening, 15 hours after 04:00; missed at 05:00 the next day.
    after = missed_after_ms("0 2,4 * * *")
    assert after is not None and after > 15 * HOUR
    assert after == 25 * HOUR
    # Weekdays only: Friday's run is followed by Monday's, so a weekend is not a miss.
    weekdays = missed_after_ms("0 6 * * 1-5")
    assert weekdays is not None and weekdays > 3 * DAY
    assert weekdays == 3 * DAY + 3 * HOUR


class TestTheScheduledJobs:
  def test_are_found_by_their_path_with_the_limit_the_route_declares(self) -> None:
    assert scheduled_job_for("/api/payments/orders/status/cron") == ScheduledJob("/api/payments/orders/status/cron", "*/15 * * * *", 300)
    assert scheduled_job_for("/api/connector/sync/cron") is None

  def test_include_the_watch_job_itself_and_no_limit_above_the_one_the_watch_assumes_for_a_row_without_one(self) -> None:
    assert scheduled_job_for("/api/health/cron-runs/cron") is not None
    for job in SCHEDULED_JOBS:
      assert job.max_duration_seconds <= 15 * 60, job.path

  def test_are_the_vercel_crons_of_the_manifest_on_the_same_schedules(self) -> None:
    # crons.csv lists every scheduled job of Accounted's vercel.json at the pin (and the pg_cron jobs).
    with CRONS_CSV.open() as f:
      vercel = {row["path"]: row["schedule"] for row in csv.DictReader(f) if row["path"].startswith("/api/") and row["status"] != "dropped"}
    assert {job.path: job.schedule for job in SCHEDULED_JOBS} == vercel
