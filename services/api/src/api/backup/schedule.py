"""When a cloud backup is due, and what a run does with its claim (port of
src/extensions/general/cloud-backup/lib/schedule.ts)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from api.auth.dates import js_date_parse
from api.backup.types import CloudSchedule

_STOCKHOLM = ZoneInfo("Europe/Stockholm")
# What the cron writes as the error of a backup whose run was ended midway; the card shows it.
INTERRUPTED_BACKUP_ERROR = "Säkerhetskopieringen avbröts innan den blev klar."
_LEFT_OVER_RUNS_BEFORE_ERROR = 3
_LEFT_OVER_RUNS_PER_DAY = 24
# A daily backup two days old has missed a night and the retries after it.
STALE_BACKUP = timedelta(hours=48)


def iso(moment: datetime) -> str:
  """`toISOString()`."""
  moment = moment.astimezone(UTC)
  return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03d}Z"


def epoch_ms(moment: datetime) -> int:
  return int(moment.timestamp() * 1000)


def _parse_ms(value: Any) -> float:
  return (js_date_parse(value) or 0) if isinstance(value, str) else 0


def _is_valid_hour(hour: Any) -> bool:
  return isinstance(hour, int | float) and not isinstance(hour, bool) and hour == int(hour) and 0 <= hour <= 23


def stockholm_slot_for_day(now: datetime, hour: int) -> datetime:
  """stockholmSlotForDay: today's HH:00 on the clock in Stockholm."""
  return now.astimezone(_STOCKHOLM).replace(hour=hour, minute=0, second=0, microsecond=0, fold=0).astimezone(UTC)


def stockholm_hour_to_utc_hour(hour: int, now: datetime | None = None) -> int:
  return stockholm_slot_for_day(now or datetime.now(UTC), hour).hour


def _slot_for_day(schedule: CloudSchedule, now: datetime) -> datetime | None:
  """Today's slot, or None when the schedule carries no valid hour. hour_local wins over the older hour_utc."""
  if _is_valid_hour(schedule.get("hour_local")):
    return stockholm_slot_for_day(now, int(schedule["hour_local"]))
  if _is_valid_hour(schedule.get("hour_utc")):
    return now.astimezone(UTC).replace(hour=int(schedule["hour_utc"]), minute=0, second=0, microsecond=0)
  return None


def is_schedule_due(schedule: CloudSchedule | None, now: datetime) -> bool:
  """isScheduleDue: today's slot has passed and nothing has been tried since. The hour need not match: what a 03:00 batch
  did not reach stays due, and the next hourly run takes it."""
  if not isinstance(schedule, dict) or not schedule.get("enabled"):
    return False
  slot = _slot_for_day(schedule, now)
  if slot is None or now < slot:
    return False
  last_attempt = schedule.get("last_auto_sync_at")
  parsed = js_date_parse(last_attempt) if isinstance(last_attempt, str) else None
  return parsed is None or parsed < epoch_ms(slot)


def last_turn_ms(schedule: CloudSchedule) -> float:
  """lastTurnMs: when the cron last gave this schedule a turn (a finished attempt, or running out of time on it), 0 when
  never. The oldest goes first, so a company that needs several runs does not use the whole budget every hour."""
  return max(_parse_ms(schedule.get("last_auto_sync_at")), _parse_ms(schedule.get("deferred_at")))


def claim_abandoned_after(by: str | None, *, self_hosted: bool) -> timedelta:
  """claimAbandonedAfterMs: how old a claim must be before the run that took it is taken to be gone. Self-hosted a large
  backup runs for as long as it takes, so its claim gets hours."""
  if self_hosted:
    return timedelta(hours=6)
  return timedelta(minutes=20) if by == "manual" else timedelta(minutes=15)


def run_claim_state(schedule: CloudSchedule, now: datetime, *, self_hosted: bool) -> Literal["free", "held", "abandoned"]:
  """runClaimState: 'held' by a run that may still be working, or 'abandoned' by one that was ended midway."""
  started_at = _parse_ms(schedule.get("sync_started_at"))
  if not started_at:
    return "free"
  age = timedelta(milliseconds=epoch_ms(now) - started_at)
  return "held" if age < claim_abandoned_after(schedule.get("sync_started_by"), self_hosted=self_hosted) else "abandoned"


def _interrupted_since_slot(schedule: CloudSchedule, now: datetime) -> bool:
  """An ended run of this night's backup has already been counted as a failure."""
  slot = _slot_for_day(schedule, now)
  interrupted_at = _parse_ms(schedule.get("interrupted_at"))
  return slot is not None and interrupted_at > 0 and interrupted_at >= epoch_ms(slot)


def failures_after_failed_attempt(schedule: CloudSchedule, now: datetime) -> int:
  """failuresAfterFailedAttempt: the count after one more failure. A night whose run was ended midway is already counted,
  so its retry failing does not count it twice: the mail says "nights in a row"."""
  counted = schedule.get("consecutive_failures") or 0
  return max(counted, 1) if _interrupted_since_slot(schedule, now) else counted + 1


@dataclass(frozen=True, slots=True)
class ScheduledRunPlan:
  """What the cron does with a due schedule. busy: another run holds the destination. run: write `schedule`, which holds
  the claim, and back up; `interrupted` says the nightly run before this one was ended midway and is counted there, and
  `took_over_manual` that a person's run was. give_up: the retry was ended too; `schedule` records the night as failed."""

  action: Literal["busy", "run", "give_up"]
  schedule: CloudSchedule | None = None
  interrupted: bool = False
  took_over_manual: bool = False


def plan_scheduled_run(schedule: CloudSchedule, now: datetime, *, self_hosted: bool) -> ScheduledRunPlan:
  """planScheduledRun. A cron claim still set is a run that was ended in the middle of this company: that night is counted
  as failed and tried once more, and when that run is ended too the night is over, so a backup that dies every time
  reaches the mail instead of being tried every hour ahead of everyone else. A person's claim says nothing about the
  nightly backup: it is taken over and nothing is counted."""
  at = iso(now)
  state = run_claim_state(schedule, now, self_hosted=self_hosted)
  if state == "held":
    return ScheduledRunPlan("busy")
  claimed: CloudSchedule = {**schedule, "sync_started_at": at, "sync_started_by": "cron", "left_over_runs": 0}
  if state == "free":
    return ScheduledRunPlan("run", claimed)
  if schedule.get("sync_started_by") == "manual":
    return ScheduledRunPlan("run", claimed, took_over_manual=True)
  if _interrupted_since_slot(schedule, now):
    failed: CloudSchedule = {
      **schedule,
      "sync_started_at": None,
      "sync_started_by": None,
      "left_over_runs": 0,
      "last_auto_sync_at": at,
      "last_auto_sync_status": "error",
      "last_auto_sync_error": INTERRUPTED_BACKUP_ERROR,
    }
    return ScheduledRunPlan("give_up", failed)
  counted: CloudSchedule = {**claimed, "interrupted_at": at, "consecutive_failures": (schedule.get("consecutive_failures") or 0) + 1}
  return ScheduledRunPlan("run", counted, interrupted=True)


def left_over_runs_to_report(runs: int) -> Literal["three_runs", "a_day"] | None:
  """leftOverRunsToReport: the third due run in a row that did not reach a company, and each full day after that. On the
  exact counts only, so it is said once and not on every run."""
  if runs == _LEFT_OVER_RUNS_BEFORE_ERROR:
    return "three_runs"
  return "a_day" if runs > 0 and runs % _LEFT_OVER_RUNS_PER_DAY == 0 else None


def backup_is_stale(schedule: CloudSchedule | None, last_saved_at: str | None, connected_at: str | None, now: datetime) -> bool:
  """backupIsStale: automatic backup is on and nothing has been saved for two days, counted from when it was switched on
  at the earliest."""
  if not schedule or not schedule.get("enabled"):
    return False
  since = max(_parse_ms(last_saved_at) or _parse_ms(connected_at), _parse_ms(schedule.get("enabled_at")))
  return since > 0 and epoch_ms(now) - since > STALE_BACKUP / timedelta(milliseconds=1)
