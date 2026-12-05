"""The scheduled jobs' facts (port of src/lib/cron/schedule.ts and scheduled-jobs.generated.ts, events.api.03).

Stub (PLAN 4.10): events owns the port; with_cron_context's run limit (platform.delta.03) needs it. A Fortknox cron is
a Dramatiq actor (PLAN 4.5), so the job is looked up by its operation where Accounted looked it up by the route path,
and max_duration_seconds is the actor's time limit where Accounted read the route's maxDuration.
"""

from dataclasses import dataclass

from api.common.port_stub import PortStub


@dataclass(frozen=True)
class ScheduledJob:
  path: str
  # Five-field cron expression, UTC.
  schedule: str
  max_duration_seconds: int


def scheduled_job_for(operation: str) -> ScheduledJob | None:
  raise PortStub("src/lib/cron/schedule.ts:scheduledJobFor")
