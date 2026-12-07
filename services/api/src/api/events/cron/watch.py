"""The cron watch: makes a scheduled job that died reach a person (port of src/lib/cron/watch.ts).

Runs every ten minutes (the common.cron_runs_watch actor, Accounted's /api/health/cron-runs/cron) over the run ledger
(cron_runs, api.events.cron.run_ledger) and looks for four things:

  timed_out  a run still 'running' a minute past its limit: it was killed. Closed here, since the run itself never
             could.
  failed     a run that raised or answered 400 or above (closed by the wrapper), and a failed run of the database's own
             scheduler (pg_cron), copied in from failed_pg_cron_runs().
  missed     a scheduled job whose last row is older than its schedule's period and grace (api.events.cron.schedule):
             it is not being called, or its start could not be recorded.

Every problem row is reported once. The rows are claimed with UPDATE ... SET alerted_at WHERE alerted_at IS NULL
RETURNING, so two overlapping watch runs never both report one; the team gets one digest per run, and each job in it is
also logged at error level with alert: true for the error tracker. A digest that could not be sent releases its claims.

A job reported within the last QUIET_HOURS for a kind of problem (failed, killed, missed) is not reported again for that
kind: its new rows of that kind are stamped with the time of that report and leave the queue, so a job failing every
minute is four mails a day, not 1,440. A new kind of problem for the same job is reported at once. The first problem
after the window is a new report.

Bounded: at most MAX_OPEN_RUNS open rows and MAX_PROBLEM_ROWS problem rows are read per run, oldest first, and ids go to
the database ID_CHUNK at a time. A claim that fails half way gives back what it took, and so does a mail that could not
be sent.

Self-hosted: nothing kills a run at its limit, so a run is called killed only after SELF_HOSTED_KILLED_AFTER_MS (the
process died), and nothing is mailed to an address the operator did not set.

Every statement commits on its own (api.events.cron.repository), as the TS's calls did.
"""

import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common import public_flags
from api.common.js_error import database_error_fields, error_message
from api.common.logger import Logger
from api.common.observability.redact import iso_string, redact_string
from api.companies.branding_config import get_branding
from api.events.cron import repository
from api.events.cron.repository import ProblemRow
from api.events.cron.schedule import SCHEDULED_JOBS, ScheduledJob, missed_after_ms
from api.mailer.service import SendEmailOptions, get_email_service
from api.mailer.user_text import escape_html
from api.settings import settings

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS

KILLED_AFTER_LIMIT_MS = MINUTE_MS
"""A run is given this long past its limit before it is called killed."""
UNKNOWN_LIMIT_MS = 15 * MINUTE_MS
"""The limit assumed for a row that carries none: above every time limit in the app (800 s)."""
SELF_HOSTED_KILLED_AFTER_MS = 6 * HOUR_MS
"""Self-hosted has no platform limit: a row still open this long belongs to a process that died."""
QUIET_HOURS = 6
"""A job already reported waits this long before it is reported again."""
RETENTION_DAYS = 45
"""Rows kept. The 30-day report needs 30; a monthly job's last run must outlive its 31-day period."""
REPORT_HORIZON_DAYS = 7
"""Problems older than this are not reported any more: the mail would be about last week."""
MAX_OPEN_RUNS = 500
MAX_PROBLEM_ROWS = 500
ID_CHUNK = 100
"""Ids per statement, as the TS sent them per `.in()` (the query string's limit)."""
PG_CRON_LOOKBACK_MS = DAY_MS
PG_CRON_PATH_PREFIX = "pg_cron:"

type ProblemStatus = Literal["failed", "timed_out", "missed"]


@dataclass(slots=True)
class CronWatchResult:
  timed_out: int = 0
  """Runs found still open past their limit and closed as killed."""
  missed: int = 0
  """Scheduled jobs found without a run inside their period and grace."""
  expected: int = 0
  """Scheduled jobs seen for the first time: their missed clock starts now."""
  pg_cron_failed: int = 0
  """Failed runs of the database's scheduler copied into the ledger."""
  reported_jobs: int = 0
  reported_runs: int = 0
  quiet_jobs: int = 0
  """Jobs with new problems inside their quiet window: stamped as covered by the earlier report."""
  mailed: bool = False
  pruned: int = 0
  errors: int = 0
  """Steps that could not run; each is logged. The run goes on past them."""
  ledger_missing: bool | None = None
  """True while the ledger's table is not there yet: nothing was done."""

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {
      "timedOut": self.timed_out,
      "missed": self.missed,
      "expected": self.expected,
      "pgCronFailed": self.pg_cron_failed,
      "reportedJobs": self.reported_jobs,
      "reportedRuns": self.reported_runs,
      "quietJobs": self.quiet_jobs,
      "mailed": self.mailed,
      "pruned": self.pruned,
      "errors": self.errors,
    }
    if self.ledger_missing is not None:
      out["ledgerMissing"] = self.ledger_missing
    return out


def _addresses(value: str | None) -> list[str]:
  return [address.strip() for address in (value or "").split(",") if "@" in address.strip()]


def get_ops_alert_recipients() -> list[str]:
  """Who gets the digest: OPS_ALERT_RECIPIENTS (comma separated) when set, else the people who already get the team's
  Peppol digest (PEPPOL_ALERT_RECIPIENTS), else the operator's own SUPPORT_RECIPIENT_EMAIL. Never the brand's default
  support address: a self-hosted install that set none of these would be mailing its job failures to the vendor."""
  for value in (settings.OPS_ALERT_RECIPIENTS, settings.PEPPOL_ALERT_RECIPIENTS, settings.SUPPORT_RECIPIENT_EMAIL):
    configured = _addresses(value)
    if configured:
      return configured
  return []


def _error_text(err: Any) -> str:
  if isinstance(err, BaseException):
    fields = database_error_fields(err)
    return fields["message"] if fields else error_message(err)
  return str(err)


def _chunks[T](items: Sequence[T], size: int) -> list[list[T]]:
  return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _ms(value: datetime) -> float:
  return value.timestamp() * 1000


def _at(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC)


def killed_after_ms(limit_ms: int | None, self_hosted: bool | None = None) -> int:
  """How long after its start a row still open counts as a killed run."""
  if self_hosted if self_hosted is not None else public_flags.is_self_hosted():
    return SELF_HOSTED_KILLED_AFTER_MS
  return (limit_ms if limit_ms is not None else UNKNOWN_LIMIT_MS) + KILLED_AFTER_LIMIT_MS


async def _close_killed_runs(session: AsyncSession, now: datetime) -> int:
  """1. Runs still open past their limit: they were killed."""
  rows = await repository.open_runs_started_before(session, now - timedelta(milliseconds=KILLED_AFTER_LIMIT_MS), MAX_OPEN_RUNS)
  killed = [row.id for row in rows if _ms(row.started_at) + killed_after_ms(row.limit_ms) < _ms(now)]
  closed = 0
  for ids in _chunks(killed, ID_CHUNK):
    closed += await repository.close_killed(session, ids, now, "No finish was recorded: the platform killed the run at its time limit.")
  return closed


@dataclass(frozen=True, slots=True)
class ScheduleVerdicts:
  expected: list[ScheduledJob]
  missed: list[ScheduledJob]


def schedule_verdicts(jobs: Sequence[ScheduledJob], latest: Mapping[str, float], now: float) -> ScheduleVerdicts:
  """2. What the schedule says about each job, from its newest ledger row (a 'missed' or 'expected' row included): a job
  with no row at all is seen for the first time and only expected from now; a job whose newest row is older than its
  period and grace is missed."""
  expected: list[ScheduledJob] = []
  missed: list[ScheduledJob] = []
  for job in jobs:
    last = latest.get(job.path)
    if last is None:
      expected.append(job)
      continue
    after = missed_after_ms(job.schedule)
    if after is not None and now - last > after:
      missed.append(job)
  return ScheduleVerdicts(expected=expected, missed=missed)


async def _record_schedule_verdicts(session: AsyncSession, now: datetime, result: CronWatchResult) -> None:
  latest = {path: _ms(started) for path, started in await repository.cron_latest_runs(session, [job.path for job in SCHEDULED_JOBS])}
  verdicts = schedule_verdicts(SCHEDULED_JOBS, latest, _ms(now))
  for job in verdicts.expected:
    await repository.insert_watch_row(
      session, path=job.path, operation="cron.watch", status="expected", started_at=now, limit_ms=job.max_duration_seconds * 1000
    )
    result.expected += 1
  for job in verdicts.missed:
    since = iso_string(_at(latest.get(job.path, _ms(now))))
    await repository.insert_watch_row(
      session,
      path=job.path,
      operation="cron.watch",
      status="missed",
      started_at=now,
      limit_ms=job.max_duration_seconds * 1000,
      error=f"No run was recorded for schedule {job.schedule} since {since}.",
    )
    result.missed += 1


async def _copy_pg_cron_failures(session: AsyncSession, now: datetime) -> int:
  """3. Failed runs of the database's own scheduler, one ledger row per job and newest failure."""
  copied = 0
  for job in await repository.failed_pg_cron_runs(session, now - timedelta(milliseconds=PG_CRON_LOOKBACK_MS)):
    path = f"{PG_CRON_PATH_PREFIX}{job.jobname}"
    if await repository.has_row_since(session, path, job.last_failed_at):
      continue
    try:
      await repository.insert_watch_row(
        session,
        path=path,
        operation="pg_cron",
        status="failed",
        started_at=job.last_failed_at,
        # The scheduler's message may quote a failing row.
        error=redact_string(f"{job.failed_runs} failed in 24 h. {job.last_message if job.last_message is not None else 'No message.'}")[:500],
      )
    except Exception as err:
      # Another pass copied the same failure between the read and here (uq_cron_runs_pg_cron_failure).
      fields = database_error_fields(err)
      if fields and fields["code"] == "23505":
        continue
      raise
    copied += 1
  return copied


@dataclass(frozen=True, slots=True)
class JobProblems:
  path: str
  rows: list[ProblemRow]


def _limit_text(row: ProblemRow) -> str:
  return f"{_js_round(row.limit_ms / 1000)} s" if row.limit_ms else "okänd gräns"


def _js_round(value: float) -> int:
  return math.floor(value + 0.5)


def _minute(value: datetime) -> str:
  """`toISOString().slice(0, 16).replace('T', ' ')`: the UTC minute."""
  return iso_string(value)[:16].replace("T", " ")


def digest_line(job: JobProblems) -> str:
  """One line of the digest: what happened to one job, how often, and its newest error."""

  def count(status: str) -> int:
    return sum(1 for row in job.rows if row.status == status)

  parts: list[str] = []
  killed, failed, missed = count("timed_out"), count("failed"), count("missed")
  newest = job.rows[-1]
  if killed > 0:
    parts.append(f"{killed} {'körning avbröts' if killed == 1 else 'körningar avbröts'} vid tidsgränsen ({_limit_text(newest)})")
  if failed > 0:
    parts.append(f"{failed} {'körning misslyckades' if failed == 1 else 'körningar misslyckades'}")
  if missed > 0:
    parts.append("ingen körning inom schemat")
  first, last = _minute(job.rows[0].started_at), _minute(newest.started_at)
  when = f"{last} UTC" if first == last else f"{first} till {last} UTC"
  detail = next((row.error for row in reversed(job.rows) if row.error), None)
  status = next((row.http_status for row in reversed(job.rows) if row.http_status), None)
  return " | ".join([job.path, ", ".join(parts), when, *([f"HTTP {status}"] if status else []), *([detail] if detail else [])])


async def _release(session: AsyncSession, log: Logger, ids: Sequence[str]) -> bool:
  """Give claimed rows back, a slice at a time; False when a slice could not be."""
  released = True
  for chunk in _chunks(ids, ID_CHUNK):
    try:
      await repository.release_claims(session, chunk)
    except Exception as err:
      released = False
      log.error("cron watch claims could not be released", {"alert": True, "reason": _error_text(err)})  # noqa: TRY400 (create_logger)
  return released


async def _claim(session: AsyncSession, log: Logger, ids: Sequence[str], at: datetime) -> set[str]:
  """Stamp unclaimed rows; only the ids the update returns were claimed by this run. A claim that fails half way gives
  back the slices it took before it raises: stamped rows nobody mails would also quiet their job for hours."""
  claimed: set[str] = set()
  try:
    for chunk in _chunks(ids, ID_CHUNK):
      claimed.update(await repository.stamp_unclaimed(session, chunk, at))
    return claimed
  except Exception:
    if claimed:
      await _release(session, log, list(claimed))
    raise


async def _report_problems(session: AsyncSession, log: Logger, now: datetime, result: CronWatchResult) -> None:
  """4. One digest of every problem row nobody has been told about."""
  rows = await repository.unreported_problems(session, now - timedelta(days=REPORT_HORIZON_DAYS), MAX_PROBLEM_ROWS)
  by_path: dict[str, list[ProblemRow]] = {}
  for row in rows:
    by_path.setdefault(row.path, []).append(row)
  if not by_path:
    return

  due: list[JobProblems] = []
  for path, job_rows in by_path.items():
    due_rows: list[ProblemRow] = []
    quiet = False
    for status in dict.fromkeys(row.status for row in job_rows):
      of_kind = [row for row in job_rows if row.status == status]
      reported = await repository.last_reported_at(session, path, status)
      if reported is not None and _ms(now) - _ms(reported) < QUIET_HOURS * HOUR_MS:
        # Covered by the report already sent for this kind: stamped with its time, so the quiet window is not moved,
        # and out of the queue.
        await _claim(session, log, [row.id for row in of_kind], reported)
        quiet = True
      else:
        due_rows.extend(of_kind)
    if quiet:
      result.quiet_jobs += 1
    if due_rows:
      due.append(JobProblems(path=path, rows=sorted(due_rows, key=lambda row: row.started_at)))
  if not due:
    return

  claimed = await _claim(session, log, [row.id for job in due for row in job.rows], now)
  jobs = [JobProblems(path=job.path, rows=[row for row in job.rows if row.id in claimed]) for job in due]
  jobs = [job for job in jobs if job.rows]
  if not jobs:
    return
  result.reported_jobs = len(jobs)
  result.reported_runs = sum(len(job.rows) for job in jobs)

  for job in jobs:
    log.error(
      "scheduled job failing",
      {
        "alert": True,
        "cron": True,
        "path": job.path,
        "runs": len(job.rows),
        "statuses": list(dict.fromkeys(row.status for row in job.rows)),
        "lastError": next((row.error for row in reversed(job.rows) if row.error), None),
      },
    )

  recipients = get_ops_alert_recipients()
  # Without recipients the error log above is the report, and the claim stands.
  if not recipients:
    return
  lines = [digest_line(job) for job in jobs]
  subject = f"[{get_branding().app_name.lower()} cron] {len(jobs)} jobb har problem"
  runs_text = "ny avvikelse" if result.reported_runs == 1 else "nya avvikelser"
  jobs_text = "schemalagt jobb" if len(jobs) == 1 else "schemalagda jobb"
  intro = (
    f"Körningsloggen visar {result.reported_runs} {runs_text} i {len(jobs)} {jobs_text}. Ett jobb av samma slag tas upp igen tidigast om {QUIET_HOURS} timmar."
  )
  sent = False
  reason = "send failed"
  try:
    email = get_email_service()
    # Without an e-mail service the error log above is the report, and the claim stands.
    if not email.is_configured():
      return
    answer = await email.send_email(
      SendEmailOptions(
        to=recipients,
        subject=subject,
        text="\n".join([intro, "", *(f"- {line}" for line in lines)]),
        html="\n".join([f"<p>{escape_html(intro)}</p>", "<ul>", *(f"<li>{escape_html(line)}</li>" for line in lines), "</ul>"]),
      )
    )
    sent = answer.success
    if not answer.success and answer.error:
      reason = answer.error
  except Exception as err:
    reason = _error_text(err)
  if sent:
    result.mailed = True
    return
  # Nothing went out: release the claims so the next run reports the lot.
  result.errors += 1
  log.error("cron watch digest could not be sent", {"alert": True, "reason": reason})
  if await _release(session, log, list(claimed)):
    result.reported_jobs = 0
    result.reported_runs = 0


TABLE_MISSING = frozenset({"42P01", "PGRST205"})
"""PostgreSQL and PostgREST's codes for a table that does not exist (yet)."""


async def watch_cron_runs(session: AsyncSession, log: Logger, now: datetime | None = None) -> CronWatchResult:
  at = now or datetime.now(UTC)
  result = CronWatchResult()
  # Until the table is there the watch has nothing to watch, and five failing steps every ten minutes would be the
  # alert storm it exists to prevent.
  try:
    await repository.probe(session)
  except Exception as err:
    fields = database_error_fields(err)
    if fields and fields["code"] in TABLE_MISSING:
      log.info("cron watch: the run ledger is not deployed yet")
      result.ledger_missing = True
      return result

  # Each step stands alone: one that cannot run is logged and the rest go on, so a broken pg_cron read never stops a
  # killed run from being reported.
  async def step(name: str, work: Callable[[], Awaitable[None]]) -> None:
    try:
      await work()
    except Exception as err:
      result.errors += 1
      log.error(f"cron watch: {name} failed", {"alert": True, "reason": _error_text(err)})  # noqa: TRY400 (create_logger)

  async def close() -> None:
    result.timed_out = await _close_killed_runs(session, at)

  async def copy() -> None:
    result.pg_cron_failed = await _copy_pg_cron_failures(session, at)

  async def prune() -> None:
    result.pruned = await repository.prune_before(session, at - timedelta(days=RETENTION_DAYS))

  await step("closing killed runs", close)
  await step("reading the schedule", lambda: _record_schedule_verdicts(session, at, result))
  await step("reading the database scheduler", copy)
  await step("reporting", lambda: _report_problems(session, log, at, result))
  await step("pruning", prune)
  return result
