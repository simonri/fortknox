"""Port of src/extensions/general/cloud-backup/lib/__tests__/schedule.test.ts."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.auth.dates import js_date_parse
from api.backup.schedule import (
  ScheduledRunPlan,
  backup_is_stale,
  claim_abandoned_after,
  failures_after_failed_attempt,
  is_schedule_due,
  last_turn_ms,
  left_over_runs_to_report,
  plan_scheduled_run,
  run_claim_state,
  stockholm_hour_to_utc_hour,
  stockholm_slot_for_day,
)
from api.backup.types import CloudSchedule
from api.tests.import_export.backup_records import SCHEDULE

NOW = datetime(2026, 7, 12, 12, 30, tzinfo=UTC)
NOW_ISO = "2026-07-12T12:30:00.000Z"
SUMMER = datetime(2026, 7, 12, 12, tzinfo=UTC)
WINTER = datetime(2026, 1, 12, 12, tzinfo=UTC)


def schedule(**overrides: Any) -> CloudSchedule:
  return {**SCHEDULE, **overrides}  # type: ignore[typeddict-item]


class TestIsScheduleDue:
  def test_not_when_missing_or_disabled(self) -> None:
    assert not is_schedule_due(None, NOW)
    assert not is_schedule_due(schedule(enabled=False), NOW)

  @pytest.mark.parametrize("hour", [-1, 24, 3.5, "x"])
  def test_not_when_hour_utc_is_invalid(self, hour: Any) -> None:
    assert not is_schedule_due(schedule(hour_utc=hour), NOW)

  @pytest.mark.parametrize("hour", [13, 23])
  def test_not_before_the_slot_has_passed(self, hour: int) -> None:
    assert not is_schedule_due(schedule(hour_utc=hour), NOW)

  @pytest.mark.parametrize("hour", [12, 3, 0])
  def test_at_or_after_the_slot_when_never_synced(self, hour: int) -> None:
    """A 03:00 company an overrun batch missed is still due at 12:30."""
    assert is_schedule_due(schedule(hour_utc=hour), NOW)

  def test_at_the_very_slot(self) -> None:
    assert is_schedule_due(schedule(hour_utc=12), SUMMER)

  @pytest.mark.parametrize(("hour", "last"), [(3, "2026-07-12T03:05:00.000Z"), (12, "2026-07-12T12:10:00.000Z")])
  def test_not_when_an_attempt_ran_since_the_slot(self, hour: int, last: str) -> None:
    assert not is_schedule_due(schedule(hour_utc=hour, last_auto_sync_at=last), NOW)

  @pytest.mark.parametrize("last", ["2026-07-11T03:05:00.000Z", "2026-07-11T23:00:00.000Z"])
  def test_when_the_last_attempt_predates_the_slot(self, last: str) -> None:
    """Yesterday's run, and a late catch-up yesterday evening, which does not swallow today's slot."""
    assert is_schedule_due(schedule(hour_utc=3, last_auto_sync_at=last), NOW)

  def test_an_unparsable_last_attempt_is_never_synced(self) -> None:
    assert is_schedule_due(schedule(hour_utc=3, last_auto_sync_at="not-a-date"), NOW)


class TestIsScheduleDueWithHourLocal:
  def test_slot_in_summer_time(self) -> None:
    """05:00 in Sweden is 03:00 UTC."""
    assert not is_schedule_due(schedule(hour_local=5), datetime(2026, 7, 12, 2, 59, tzinfo=UTC))
    assert is_schedule_due(schedule(hour_local=5), datetime(2026, 7, 12, 3, 1, tzinfo=UTC))

  def test_slot_in_winter_time(self) -> None:
    """The same 05:00 is 04:00 UTC."""
    assert not is_schedule_due(schedule(hour_local=5), datetime(2026, 1, 12, 3, 30, tzinfo=UTC))
    assert is_schedule_due(schedule(hour_local=5), datetime(2026, 1, 12, 4, 1, tzinfo=UTC))

  def test_wins_over_the_legacy_hour_utc(self) -> None:
    assert is_schedule_due(schedule(hour_utc=23, hour_local=5), NOW)

  def test_already_ran_today_respects_the_stockholm_slot(self) -> None:
    assert not is_schedule_due(schedule(hour_local=5, last_auto_sync_at="2026-07-12T03:05:00.000Z"), SUMMER)
    assert is_schedule_due(schedule(hour_local=5, last_auto_sync_at="2026-07-11T03:05:00.000Z"), SUMMER)


class TestStockholmHours:
  def test_five_is_three_utc_in_summer_and_four_in_winter(self) -> None:
    assert stockholm_hour_to_utc_hour(5, SUMMER) == 3
    assert stockholm_hour_to_utc_hour(5, WINTER) == 4

  def test_midnight(self) -> None:
    assert stockholm_hour_to_utc_hour(0, SUMMER) == 22
    assert stockholm_hour_to_utc_hour(0, WINTER) == 23

  def test_the_hour_a_clock_change_skips_or_repeats(self) -> None:
    """The offsets stockholmSlotForDay tries: the skipped 02:00 falls back to +01:00, the repeated one is the first."""
    assert stockholm_slot_for_day(datetime(2026, 3, 29, 12, tzinfo=UTC), 2) == datetime(2026, 3, 29, 1, tzinfo=UTC)
    assert stockholm_slot_for_day(datetime(2026, 10, 25, 12, tzinfo=UTC), 2) == datetime(2026, 10, 25, 0, tzinfo=UTC)


class TestRunClaimState:
  def state(self, *, self_hosted: bool = False, **claim: Any) -> str:
    return run_claim_state(schedule(**claim), NOW, self_hosted=self_hosted)

  def test_free_without_a_claim_held_while_its_run_can_be_alive_abandoned_after(self) -> None:
    assert self.state() == "free"
    assert self.state(sync_started_at=None) == "free"
    assert self.state(sync_started_at="2026-07-12T12:16:00.000Z") == "held"
    assert self.state(sync_started_at="2026-07-12T11:32:00.000Z") == "abandoned"

  def test_a_manual_run_gets_longer(self) -> None:
    sixteen_minutes_ago = "2026-07-12T12:14:00.000Z"
    assert self.state(sync_started_at=sixteen_minutes_ago, sync_started_by="cron") == "abandoned"
    assert self.state(sync_started_at=sixteen_minutes_ago, sync_started_by="manual") == "held"
    assert claim_abandoned_after("manual", self_hosted=False) > timedelta(seconds=800)

  def test_self_hosted_holds_any_claim_for_hours(self) -> None:
    three_hours_ago = "2026-07-12T09:30:00.000Z"
    for by in ("cron", "manual"):
      assert self.state(sync_started_at=three_hours_ago, sync_started_by=by, self_hosted=True) == "held"
      assert self.state(sync_started_at=three_hours_ago, sync_started_by=by) == "abandoned"
    assert self.state(sync_started_at="2026-07-12T05:00:00.000Z", sync_started_by="cron", self_hosted=True) == "abandoned"


class TestPlanScheduledRun:
  def plan(self, **overrides: Any) -> ScheduledRunPlan:
    return plan_scheduled_run(schedule(**overrides), NOW, self_hosted=False)

  def test_claims_a_free_schedule_and_ends_its_wait(self) -> None:
    claimed = schedule(consecutive_failures=2, sync_started_at=NOW_ISO, sync_started_by="cron", left_over_runs=0)
    assert self.plan(consecutive_failures=2, left_over_runs=4) == ScheduledRunPlan("run", claimed)

  def test_leaves_a_schedule_another_run_holds(self) -> None:
    assert self.plan(sync_started_at="2026-07-12T12:29:00.000Z") == ScheduledRunPlan("busy")

  def test_counts_an_abandoned_cron_claim_as_this_nights_failure_and_retries(self) -> None:
    last = "2026-07-11T03:02:00.000Z"
    plan = self.plan(last_auto_sync_at=last, sync_started_at="2026-07-12T11:02:00.000Z", sync_started_by="cron")
    # last_auto_sync_at stands: the retry is what decides the night.
    claimed = schedule(
      last_auto_sync_at=last, sync_started_at=NOW_ISO, sync_started_by="cron", left_over_runs=0, interrupted_at=NOW_ISO, consecutive_failures=1
    )
    assert plan == ScheduledRunPlan("run", claimed, interrupted=True)

  def test_takes_over_a_manual_claim_without_counting_anything(self) -> None:
    plan = self.plan(consecutive_failures=1, sync_started_at="2026-07-12T11:02:00.000Z", sync_started_by="manual")
    claimed = schedule(sync_started_by="cron", sync_started_at=NOW_ISO, consecutive_failures=1, left_over_runs=0)
    assert plan == ScheduledRunPlan("run", claimed, took_over_manual=True)

  def test_gives_the_night_up_when_the_retry_was_ended_too(self) -> None:
    killed = "2026-07-12T11:00:30.000Z"
    plan = self.plan(consecutive_failures=1, interrupted_at=killed, sync_started_at=killed, sync_started_by="cron")
    failed = schedule(
      consecutive_failures=1,
      interrupted_at=killed,
      sync_started_at=None,
      sync_started_by=None,
      left_over_runs=0,
      last_auto_sync_at=NOW_ISO,
      last_auto_sync_status="error",
      last_auto_sync_error="Säkerhetskopieringen avbröts innan den blev klar.",
    )
    assert plan == ScheduledRunPlan("give_up", failed)
    assert not is_schedule_due(plan.schedule, NOW + timedelta(hours=1))

  def test_allows_the_retry_again_the_next_night(self) -> None:
    """Yesterday's kill; today's 03:00 slot came after it."""
    plan = self.plan(consecutive_failures=1, interrupted_at="2026-07-11T04:00:30.000Z", sync_started_at="2026-07-12T11:00:30.000Z")
    assert (plan.action, plan.interrupted) == ("run", True)
    assert plan.schedule is not None
    assert plan.schedule["consecutive_failures"] == 2


def test_failures_after_a_failed_attempt_count_an_ended_night_once() -> None:
  assert failures_after_failed_attempt(schedule(consecutive_failures=2), NOW) == 3
  assert failures_after_failed_attempt(schedule(consecutive_failures=2, interrupted_at="2026-07-12T11:00:30.000Z"), NOW) == 2


def test_last_turn_is_the_later_of_the_last_attempt_and_the_last_deferral() -> None:
  assert last_turn_ms(schedule()) == 0
  turns = schedule(last_auto_sync_at="2026-07-11T03:02:00.000Z", deferred_at="2026-07-12T11:02:00.000Z")
  assert last_turn_ms(turns) == js_date_parse("2026-07-12T11:02:00.000Z")


def test_left_over_runs_are_reported_on_the_third_and_each_full_day() -> None:
  reported = {runs: said for runs in range(49) if (said := left_over_runs_to_report(runs))}
  assert reported == {3: "three_runs", 24: "a_day", 48: "a_day"}


class TestBackupIsStale:
  def test_when_nothing_was_saved_for_two_days(self) -> None:
    assert backup_is_stale(schedule(), "2026-07-10T12:00:00.000Z", None, NOW)
    assert not backup_is_stale(schedule(), "2026-07-11T03:05:00.000Z", None, NOW)

  def test_not_with_automatic_backup_off(self) -> None:
    assert not backup_is_stale(schedule(enabled=False), "2026-06-01T12:00:00.000Z", None, NOW)
    assert not backup_is_stale(None, "2026-06-01T12:00:00.000Z", None, NOW)

  def test_counts_from_when_it_was_switched_on_over_an_old_manual_backup(self) -> None:
    saved = "2026-07-01T12:00:00.000Z"
    assert not backup_is_stale(schedule(enabled_at="2026-07-12T09:00:00.000Z"), saved, None, NOW)
    assert backup_is_stale(schedule(enabled_at="2026-07-10T09:00:00.000Z"), saved, None, NOW)

  def test_before_the_first_backup_counts_from_the_connection(self) -> None:
    assert not backup_is_stale(schedule(), None, "2026-07-12T09:00:00.000Z", NOW)
    assert backup_is_stale(schedule(), None, "2026-07-09T09:00:00.000Z", NOW)
