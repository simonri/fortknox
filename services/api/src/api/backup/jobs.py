"""The automatic cloud backup (port of src/app/api/extensions/cloud-backup/auto-sync/cron/route.ts), actor
`backup.auto_sync` (0 * * * *; PLAN 4.5). Every (company, provider) pair whose daily slot has passed, and that has not been
tried since, gets a full backup; the pair that has waited longest goes first, and what a run does not reach stays due.

Each pair runs under a claim on its schedule record (api.backup.run_claim), so neither a second delivery of the cron nor a
person's "Synka nu" uploads the same archives beside it. The rows read at the start only say who is due and in which
order: the record is read again right before its claim, and every write lands only on the version read. Failures are
counted per provider and mailed on a dead token (once per incident) and after three failed nights.

`backup.first_sync` is no cron: the OAuth callback enqueues it.

The records' reads and writes each take a session of their own, since every write is committed as it is made.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.backup import alert, run_claim, sync
from api.backup.alert import ALERT_FAILURE_THRESHOLD, BackupAlertInput, BackupAlertKind, should_send_backup_alert
from api.backup.providers import CLOUD_PROVIDERS, CloudStorageProvider, get_provider
from api.backup.run_claim import ScheduleKey, ScheduleRow
from api.backup.schedule import (
  claim_abandoned_after,
  epoch_ms,
  failures_after_failed_attempt,
  is_schedule_due,
  iso,
  last_turn_ms,
  left_over_runs_to_report,
  plan_scheduled_run,
)
from api.backup.types import CloudConnection, CloudReauthReason, CloudSchedule
from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.common.logger import create_logger
from api.common.public_flags import is_self_hosted
from api.settings import settings
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

log = create_logger("cloud-backup")
_OPERATION: Final = "cron.cloud_backup_auto_sync"
# No company and no file starts after this: one archive with its documents has taken up to 140 s to build and upload.
START_CUTOFF_MS: Final = 150_000
# maxDuration of the extension route whose `after()` ran the first backup.
FIRST_SYNC_TIME_LIMIT_MS: Final = 800_000


def _now() -> datetime:
  return datetime.now(UTC)


@asynccontextmanager
async def _service_session() -> AsyncIterator[AsyncSession]:
  with db_context(DBContext(actor_type="cron", actor_label=_OPERATION)):
    async with AsyncSessionMaker() as session:
      yield session
      await session.commit()


@dataclass(frozen=True, slots=True)
class _Candidate:
  company_id: UUID
  user_id: UUID
  provider: CloudStorageProvider
  # As read at the start of the run, for the due check and the order only.
  schedule: CloudSchedule
  version: datetime

  @property
  def key(self) -> ScheduleKey:
    return ScheduleKey(self.company_id, self.provider.keys.schedule)


@dataclass(slots=True)
class _Run:
  ctx: CronContext
  connections: dict[tuple[UUID, str], CloudConnection]
  start_deadline: int
  results: list[dict[str, Any]] = field(default_factory=list)

  def _add(self, candidate: _Candidate, status: Literal["success", "error", "skipped", "deferred"], error: str | None = None) -> None:
    result = {"companyId": str(candidate.company_id), "provider": candidate.provider.id, "status": status}
    self.results.append(result | ({"error": error} if error is not None else {}))

  async def _maybe_alert(
    self,
    candidate: _Candidate,
    kind: BackupAlertKind,
    failures: int,
    error_message: str | None,
    last_alert_at: str | None,
    reauth_reason: CloudReauthReason | None = None,
  ) -> str | None:
    """Send the failure mail if it is time for one; the new last_alert_at."""
    if not should_send_backup_alert(kind, failures, last_alert_at, _now()):
      return last_alert_at
    given = BackupAlertInput(
      company_id=candidate.company_id,
      user_id=candidate.user_id,
      provider_label=candidate.provider.label,
      kind=kind,
      consecutive_failures=failures,
      error_message=error_message,
      origin=settings.FRONTEND_BASE_URL,
      reauth_reason=reauth_reason,
    )
    async with _service_session() as session:
      sent = await alert.send_backup_failure_alert(session, given)
    return iso(_now()) if sent else last_alert_at

  async def _patch(
    self, candidate: _Candidate, known: ScheduleRow, what: str, change: Callable[[CloudSchedule], CloudSchedule | None], *, mailed: bool
  ) -> None:
    """Change the record as it is then; a failure is logged, never raised. `mailed`: a failure mail went out with what is
    being written. When the write does not land, the next run counts from the count before it and may mail again, and the
    log line says so."""
    fields = {"companyId": str(candidate.company_id), "provider": candidate.provider.id, "failureMailSent": mailed}
    message = f"failed to persist {what}"
    if mailed:
      message += " after a failure mail was sent: the next run may count this failure and mail again"
    try:
      async with _service_session() as session:
        outcome = await run_claim.patch_schedule_row(session, candidate.key, known, change)
    except Exception as err:
      self.ctx.log.error(message, error=str(err), **fields)  # noqa: TRY400
      return
    if outcome == "gone":
      self.ctx.log.warning(f"{what} not recorded: the destination was disconnected during the run", **fields)
    elif outcome != "written":
      # 'left': the claim was taken over while this run was working. 'lost': the record kept changing under every try.
      self.ctx.log.error(message, outcome=outcome, **fields)

  async def _patch_alert_time(self, candidate: _Candidate, known: ScheduleRow, last_alert_at: str | None) -> None:
    if last_alert_at != known.value.get("last_alert_at"):
      await self._patch(candidate, known, "alert state", lambda current: {**current, "last_alert_at": last_alert_at}, mailed=True)

  async def back_up(self, candidate: _Candidate) -> None:
    """One pair's turn."""
    company = {"companyId": str(candidate.company_id), "provider": candidate.provider.id}
    try:
      async with _service_session() as session:
        row = await run_claim.read_schedule_row(session, candidate.key)
    except Exception as err:
      self.ctx.log.error("failed to read backup schedule", error=str(err), **company)  # noqa: TRY400
      self._add(candidate, "error", "claim_failed")
      return
    # Done, or tried until out of time, by another run since the read; or switched off, or disconnected.
    if row is None or not is_schedule_due(row.value, _now()) or last_turn_ms(row.value) > last_turn_ms(candidate.schedule):
      self._add(candidate, "skipped", "no_longer_due")
      return

    connection = self.connections.get((candidate.company_id, candidate.provider.keys.connection))
    if connection is not None and connection.get("status") == "needs_reauth":
      await self._skip_dead_connection(candidate, row, connection)
      return

    schedule = row.value
    plan = plan_scheduled_run(schedule, _now(), self_hosted=is_self_hosted())
    if plan.schedule is None:
      self._add(candidate, "skipped", "in_progress")
      return
    try:
      async with _service_session() as session:
        version = await run_claim.write_schedule_at_version(session, candidate.key, row.version, plan.schedule)
    except Exception as err:
      self.ctx.log.error("failed to claim backup run", error=str(err), **company)  # noqa: TRY400
      self._add(candidate, "error", "claim_failed")
      return
    if version is None:
      # Another run's claim, or the person's edit, since the read. The next run looks again.
      self._add(candidate, "skipped", "in_progress")
      return
    claimed = ScheduleRow(plan.schedule, version)

    if plan.took_over_manual:
      self.ctx.log.warning("a manual backup run never released its claim; taken over", startedAt=schedule.get("sync_started_at"), **company)
    failures = plan.schedule.get("consecutive_failures") or 0
    if plan.action == "give_up" or plan.interrupted:
      # The third night is also the person's mail; after that the schedule's own record carries it.
      log = self.ctx.log.error if failures <= ALERT_FAILURE_THRESHOLD else self.ctx.log.warning
      log(
        "cloud backup run was ended before this company finished",
        startedAt=schedule.get("sync_started_at"),
        consecutiveFailures=failures,
        retried=plan.action == "run",
        **company,
      )
    if plan.action == "give_up":
      error = plan.schedule["last_auto_sync_error"]
      last_alert_at = await self._maybe_alert(candidate, "repeated_failures", failures, error, plan.schedule.get("last_alert_at"))
      await self._patch_alert_time(candidate, claimed, last_alert_at)
      self._add(candidate, "error", error)
      return
    await self._sync(candidate, claimed)

  async def _skip_dead_connection(self, candidate: _Candidate, row: ScheduleRow, connection: CloudConnection) -> None:
    """The schedule keeps showing the failure of the night the dead token was found. A token can also go dead in a manual
    sync, which never mails, so the incident is mailed here once."""
    schedule = row.value
    alerted_at, since = schedule.get("last_alert_at"), connection.get("needs_reauth_at")
    if not (alerted_at and since and _is_at_or_after(alerted_at, since)):
      failures = schedule.get("consecutive_failures") or 0
      last_alert_at = await self._maybe_alert(candidate, "needs_reauth", failures, None, alerted_at, connection.get("needs_reauth_reason"))
      await self._patch_alert_time(candidate, row, last_alert_at)
    self._add(candidate, "skipped", "needs_reauth")

  async def _sync(self, candidate: _Candidate, claimed: ScheduleRow) -> None:
    # api.jobs imports this module first, before api.common.error_messages' import cycle (through api.auth) can resolve.
    from api.common.error_messages import get_error_message

    claimed_at, prior_alert = claimed.value.get("sync_started_at"), claimed.value.get("last_alert_at")

    async def finish(what: str, outcome: dict[str, Any]) -> None:
      """The outcome goes onto the record as it is when the run ends, and only while the claim is this run's."""

      def change(current: CloudSchedule) -> CloudSchedule | None:
        if current.get("sync_started_at") != claimed_at:
          return None
        return {**current, "sync_started_at": None, "sync_started_by": None, **outcome}  # type: ignore[typeddict-item]

      await self._patch(candidate, claimed, what, change, mailed="last_alert_at" in outcome and outcome["last_alert_at"] != prior_alert)

    try:
      async with _service_session() as session:
        result = await sync.perform_sync(
          session,
          company_id=candidate.company_id,
          user_id=candidate.user_id,
          origin=settings.FRONTEND_BASE_URL,
          provider=candidate.provider,
          include_documents=True,
          allow_document_fallback=True,
          start_deadline=self.start_deadline,
        )
    except Exception as err:
      self.ctx.log.error("cloud backup sync failed for company", error=str(err), companyId=str(candidate.company_id), provider=candidate.provider.id)  # noqa: TRY400
      result = sync.SyncFailed("internal", str(err))
      what, error = "failure state", str(get_error_message(err))
      kept_error: str | None = error[:200]
    else:
      what, error = "sync outcome", str(get_error_message(result.message)) if isinstance(result, sync.SyncFailed) else None
      kept_error = error

    if isinstance(result, sync.SyncFailed) and result.reason == "deferred":
      # Not an attempt: the schedule stays due, and the next run takes this company after those that had no turn.
      await finish("deferral", {"deferred_at": iso(_now())})
      self._add(candidate, "deferred")
      return

    failures, last_alert_at = 0, prior_alert
    if isinstance(result, sync.SyncFailed):
      failures = failures_after_failed_attempt(claimed.value, _now())
      kind: BackupAlertKind = "needs_reauth" if result.reason == "needs_reauth" else "repeated_failures"
      last_alert_at = await self._maybe_alert(candidate, kind, failures, kept_error, prior_alert, result.reauth_reason)
    status: Literal["success", "error"] = "error" if isinstance(result, sync.SyncFailed) else "success"
    await finish(
      what,
      {
        "last_auto_sync_at": iso(_now()),
        "last_auto_sync_status": status,
        "last_auto_sync_error": kept_error,
        "consecutive_failures": failures,
        "last_alert_at": last_alert_at,
      },
    )
    self._add(candidate, status, error)

  async def count_left_over(self, pairs: Sequence[_Candidate]) -> None:
    """Pairs the run never reached. A spill into the next hour is normal; a pair left over three due runs in a row means
    the cron is not keeping up. Written at the version this run read: a record that changed since had a turn or an edit."""
    three_runs = a_day = 0
    failures: list[Exception] = []
    for candidate in pairs:
      runs = (candidate.schedule.get("left_over_runs") or 0) + 1
      try:
        async with _service_session() as session:
          written = await run_claim.write_schedule_at_version(session, candidate.key, candidate.version, {**candidate.schedule, "left_over_runs": runs})
      except Exception as err:
        failures.append(err)
        continue
      report = left_over_runs_to_report(runs) if written else None
      three_runs += report == "three_runs"
      a_day += report == "a_day"
    if failures:
      self.ctx.log.error("failed to count cloud backups left over at the time budget", error=str(failures[0]), failedWrites=len(failures), leftOver=len(pairs))
    if three_runs or a_day:
      oldest_turn = min(last_turn_ms(candidate.schedule) for candidate in pairs)
      self.ctx.log.error(
        "cloud backups left over at the time budget run after run",
        leftOver=len(pairs),
        threeRunsInARow=three_runs,
        aDayOfRuns=a_day,
        hoursSinceOldestBackupAttempt=int((epoch_ms(_now()) - oldest_turn) / 3_600_000 + 0.5) if oldest_turn > 0 else None,
      )


def _is_at_or_after(moment: str, since: str) -> bool:
  at, start = js_date_parse(moment), js_date_parse(since)
  return at is not None and start is not None and at >= start


async def _connections(ctx: CronContext, candidates: Sequence[_Candidate]) -> dict[tuple[UUID, str], CloudConnection]:
  """The due pairs' connections: one that needs reconnecting is skipped, not tried every night. When they cannot be read
  every pair is tried, and perform_sync finds the dead tokens again."""
  try:
    async with _service_session() as session:
      found = await session.execute(
        text("SELECT company_id, key, value FROM extension_data WHERE extension_id = 'cloud-backup' AND key = ANY(:keys) AND company_id = ANY(:companies)"),
        {"keys": list({c.provider.keys.connection for c in candidates}), "companies": list({c.company_id for c in candidates})},
      )
      return {(row.company_id, row.key): row.value for row in found if row.value}
  except Exception as err:
    ctx.log.warning("failed to fetch connections for reauth check", message=str(err))
    return {}


@with_cron_context(_OPERATION)
async def run_auto_sync(ctx: CronContext) -> dict[str, Any]:
  now = _now()
  provider_by_key = {provider.keys.schedule: provider for provider in CLOUD_PROVIDERS}
  async with _service_session() as session:
    rows = (
      await session.execute(
        text("SELECT company_id, user_id, key, value, updated_at FROM extension_data WHERE extension_id = 'cloud-backup' AND key = ANY(:keys) ORDER BY id"),
        {"keys": list(provider_by_key)},
      )
    ).all()
  if not rows:
    return {"message": "No schedules configured", "processed": 0}

  candidates: list[_Candidate] = []
  unconfigured: dict[str, int] = {}
  for row in rows:
    provider = provider_by_key[row.key]
    if not is_schedule_due(row.value, now):
      continue
    # Without credentials every sync would fail on the token refresh and use up the failure count.
    if not provider.is_configured():
      unconfigured[provider.id] = unconfigured.get(provider.id, 0) + 1
      continue
    candidates.append(_Candidate(row.company_id, row.user_id, provider, row.value, row.updated_at))
  if unconfigured:
    ctx.log.error("due backups skipped: provider has no OAuth credentials in this environment", skipped=unconfigured)
  if not candidates:
    return {"message": "No companies due this hour", "checked": len(rows), "processed": 0}

  candidates.sort(key=lambda candidate: last_turn_ms(candidate.schedule))
  run = _Run(ctx, await _connections(ctx, candidates), epoch_ms(_now()) + START_CUTOFF_MS)

  # The pairs no company will start are known the moment the cutoff passes, and are counted then: the file in flight can
  # run on until the actor's own limit ends the run, and with it anything left to do after the loop.
  started = -1
  counted = asyncio.Event()

  async def count_at_cutoff() -> None:
    await asyncio.sleep(max(0, run.start_deadline - epoch_ms(_now())) / 1000)
    counted.set()
    await run.count_left_over(candidates[started + 1 :])

  cutoff = asyncio.create_task(count_at_cutoff())
  left_over: list[_Candidate] = []
  try:
    for index, candidate in enumerate(candidates):
      if epoch_ms(_now()) >= run.start_deadline:
        left_over = candidates[index:]
        ctx.log.info("time budget reached", processedSoFar=len(run.results), skipped=len(left_over))
        break
      started = index
      await run.back_up(candidate)
  finally:
    if not counted.is_set():
      cutoff.cancel()
  if counted.is_set():
    await cutoff
  else:
    with contextlib.suppress(asyncio.CancelledError):
      await cutoff
    await run.count_left_over(left_over)

  by_status = {status: sum(r["status"] == status for r in run.results) for status in ("success", "error", "skipped", "deferred")}
  ctx.log.info(
    "cloud backup cron summary",
    processed=len(run.results),
    succeeded=by_status["success"],
    failed=by_status["error"],
    skipped=by_status["skipped"],
    deferred=by_status["deferred"],
  )
  return {
    "checked": len(rows),
    "candidates": len(candidates),
    "processed": len(run.results),
    "successes": by_status["success"],
    "errors": by_status["error"],
    "skipped": by_status["skipped"],
    "deferred": by_status["deferred"],
    "results": run.results,
  }


@actor(actor_name="backup.auto_sync", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 * * * *"), max_retries=0)
async def auto_sync() -> None:
  await run_auto_sync()


async def run_first_sync(user_id: str, company_id: str, provider_id: str, origin: str) -> None:
  """The first backup after a connect, which the OAuth callback enqueues so that the person is back on the page while the
  archive builds. Under the run claim: a new schedule is due at once, so the hourly cron can start on the same destination
  meanwhile, and a first Drive upload has no file to update."""
  provider = get_provider(provider_id)
  assert provider is not None
  company, user = UUID(company_id), UUID(user_id)
  with db_context(DBContext(actor_type="system", actor_label="backup.first_sync")):
    async with AsyncSessionMaker() as session:

      async def back_up() -> sync.SyncDone | sync.SyncFailed:
        return await sync.perform_sync(
          session, company_id=company, user_id=user, origin=origin, provider=provider, include_documents=True, allow_document_fallback=True
        )

      try:
        result = await run_claim.with_manual_run_claim(session, ScheduleKey(company, provider.keys.schedule), back_up)
        await session.commit()
      except Exception as err:
        log.error(f"initial {provider_id} sync after connect failed", err, {"companyId": company_id})  # noqa: TRY400 - create_logger's error
        return
      if result is None:
        log.info(f"initial {provider_id} sync left to the run already in progress", {"companyId": company_id})


def first_sync_time_limit_ms(*, self_hosted: bool) -> int:
  """Accounted has no limit self-hosted, where a large backup runs for as long as it takes; here it ends when its claim
  counts as abandoned, since another run may then start on the same destination."""
  if self_hosted:
    return int(claim_abandoned_after("manual", self_hosted=True).total_seconds() * 1000)
  return FIRST_SYNC_TIME_LIMIT_MS


@actor(actor_name="backup.first_sync", priority=TaskPriority.LOW, time_limit=first_sync_time_limit_ms(self_hosted=is_self_hosted()), max_retries=0)
async def first_sync(user_id: str, company_id: str, provider_id: str, origin: str) -> None:
  await run_first_sync(user_id, company_id, provider_id, origin)
