"""The scheduled jobs' facts (port of src/lib/cron/schedule.ts and scheduled-jobs.generated.ts, events.api.03).

Stub (PLAN 4.10): events owns the port; with_cron_context's run limit (platform.delta.03) needs it. A Fortknox cron is
a Dramatiq actor (PLAN 4.5), so the job is looked up by its operation where Accounted looked it up by the route path,
and max_duration_seconds is the actor's time limit where Accounted read the route's maxDuration. Tracked as a stub by
its row in docs/port/manifest/stubs/platform.csv.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ScheduledJob:
  path: str
  # Five-field cron expression, UTC.
  schedule: str
  max_duration_seconds: int


def scheduled_job_for(operation: str) -> ScheduledJob | None:
  """The scheduled job behind an operation. Stub: None, what the TS answers for a path the schedule does not list,
  so a run is recorded without a limit and the bookkeeping after it keeps its own caps until events.api.03 lands."""
  return None
