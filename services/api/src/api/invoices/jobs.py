"""Invoicing's worker jobs (invoicing.api.02).

The recurring invoice job replaces GET/POST /api/invoices/recurring/cron: hourly at the top of the hour (UTC), as
vercel.json ran it. Each schedule's run is api.invoices.recurring_schedule_run, in sessions of its own: the claim commits
before the invoice is created, and the record before its email leaves.

The delivery PII redaction job replaces Accounted's pg_cron job `SELECT public.redact_expired_invoice_delivery_pii()`
(daily 03:15 UTC; invoicing.api.06).

The collections jobs replace GET /api/collections/ladder/cron and GET /api/collections/sync/cron, and
reminders_batch replaces GET /api/reminders/batch/cron (invoicing.api.15). The forward drain is the after() of
src/lib/collections/forward-hook.ts (invoicing.api.18).
"""

import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.cron_context import CronContext, CronFailure, CronItemContext, with_cron_context
from api.common.dates import add_days_iso
from api.common.db import DBContext, set_session_context
from api.invoices.collection_forward_hook import FORWARD_DRAIN_ACTOR
from api.invoices.collection_forwarding import ForwardDrainDeps, drain_collection_forwards
from api.invoices.collections_autopilot import LADDER_RUN_BUDGET_MS, run_ladder_cron
from api.invoices.collections_bank_sweep import SweepDeps, sweep_collection_payments
from api.invoices.collections_rows import failure_text
from api.invoices.collections_sweep_hook import SWEEP_ACTOR
from api.invoices.collections_sync import run_collections_sync
from api.invoices.delivery_evidence import redact_expired_invoice_delivery_pii
from api.invoices.recurring_run_date import get_stockholm_date_hour
from api.invoices.recurring_schedule_claim import RunSessions, is_held_for_a_person, write_unless_run_since
from api.invoices.recurring_schedule_run import run_recurring_schedule
from api.invoices.recurring_schedule_service import compute_next_run_date, roll_next_run_date_forward
from api.invoices.reminders_gather import run_reminder_batch_cron
from api.onboarding import service as onboarding_service
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# ── recurring/cron ───────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class RecurringRunSummary:
  success: bool
  total: int
  succeeded: int
  failed: int
  not_reached: int
  failures: list[CronFailure]
  results: list[dict[str, Any]]


# No schedule is claimed this far into the run: a claim taken just before the job's time limit (300 s, Accounted's
# maxDuration) would be killed mid-run. Schedules not reached are due at the next hourly run.
RUN_BUDGET_MS = 200_000
RECURRING_TIME_LIMIT_MS = 300_000

# How many days after its missed date a held schedule is still said as an error.
HELD_REPORT_DAYS = 7

# Oldest due date first, then id: a stable order, so a run that is cut short leaves the same tail for the next hour.
_DUE_SCHEDULES = """
  SELECT s.*, COALESCE((SELECT json_agg(to_jsonb(it) ORDER BY it.sort_order, it.created_at, it.id) FROM recurring_invoice_schedule_items it
                         WHERE it.schedule_id = s.id), '[]'::json) AS items
    FROM recurring_invoice_schedules s
   WHERE s.status = 'active' AND s.next_run_date <= CAST(CAST(:today AS text) AS date)
   ORDER BY s.next_run_date, s.id
"""


def now_utc() -> datetime:
  """The run's instant (`new Date()`); tests pin it."""
  return datetime.now(UTC)


@asynccontextmanager
async def _company_session(company_id: Any) -> AsyncIterator[AsyncSession]:
  async with AsyncSessionMaker() as session:
    await set_session_context(session, DBContext(company_id=UUID(str(company_id)), actor_type="cron"))
    yield session


def _company_sessions(company_id: Any) -> RunSessions:
  return lambda: _company_session(company_id)


def _elapsed_ms(ctx: CronContext) -> float:
  """`Date.now() - ctx.startedAt`; tests pin it."""
  return time.time() * 1000 - ctx.started_at


def _retry_warning(day: str, reason: str) -> str:
  """What a failed run given back leaves: the hour after retries it."""
  return f"Körningen {day} misslyckades: {reason}. Nytt försök görs automatiskt varje timme idag."


def _held_report_due(schedule: Mapping[str, Any], now: datetime, today: str) -> bool:
  """Whether this run says a held schedule as an error: once a day for the week after its missed date, by the run in the
  hour (UTC) of the claim or hold its last run left. Every day has that hour, where the schedule's Stockholm send hour is
  missing on the spring DST day; and a run that is missed costs one day's line, not the only one."""
  if today > add_days_iso(schedule["next_run_date"], HELD_REPORT_DAYS):
    return False
  last_run_at = schedule.get("last_run_at")
  hour = datetime.fromisoformat(last_run_at).astimezone(UTC).hour if last_run_at else 0
  return now.astimezone(UTC).hour == hour


@with_cron_context("cron.recurring_invoices")
async def run_recurring_invoices(ctx: CronContext) -> RecurringRunSummary:
  """Users pick a send hour in Swedish local time (send_hour, Europe/Stockholm). Hourly, each active schedule due
  today sends once that hour has arrived. Never for a date in the past: a stale schedule rolls forward to its next
  occurrence WITHOUT generating anything. Paused schedules are ignored. A failure on one schedule never blocks the rest;
  on failure next_run_date stays so a later run retries. The run itself, claim to closing warning, is
  run_recurring_schedule, the one "Skapa faktura nu" makes too."""
  now = now_utc()
  # "Today" and the hour in Swedish local time; the roll-forward math runs on the Stockholm calendar day.
  today_stockholm, current_hour = get_stockholm_date_hour(now)
  stockholm_today = datetime.fromisoformat(today_stockholm).date()

  try:
    async with AsyncSessionMaker() as session:
      schedules = [pg_row(r) for r in (await session.execute(text(_DUE_SCHEDULES), {"today": today_stockholm})).mappings().all()]
  except Exception:
    ctx.log.exception("failed to load due recurring schedules")
    raise

  ctx.log.info("recurring invoice cron starting", dueCount=len(schedules), todayStockholm=today_stockholm, currentHour=current_hour)
  results: list[dict[str, Any]] = []
  not_reached = 0

  async def run_one(schedule: dict[str, Any], item_ctx: CronItemContext) -> None:
    schedule_id = str(schedule["id"])
    sessions = _company_sessions(schedule["company_id"])
    held = is_held_for_a_person(schedule.get("last_run_warning"))
    # 1. Missed a prior day: never send for the past. Roll forward on the schedule's own month grid (anchored on the
    #    missed date, so a quarterly schedule keeps its phase) without generating, and surface the skip.
    if schedule["next_run_date"] < today_stockholm:
      # A run that did not settle left the schedule for a person: no roll and no new warning, the one on the recurring
      # invoices page says what to do. Said as an error once a day for a week; the other runs pass it by quietly.
      if held:
        if _held_report_due(schedule, now, today_stockholm):
          item_ctx.log.error(
            "recurring schedule held for a person: its last run did not settle and may have left an invoice the schedule does not record",
            error="recurring schedule held after a run that did not settle",
            scheduleId=schedule_id,
            missedDate=schedule["next_run_date"],
            lastInvoiceId=schedule.get("last_invoice_id"),
          )
        results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "held_for_a_person"})
        return
      rolled_next = roll_next_run_date_forward(
        schedule["next_run_date"], stockholm_today, schedule["day_of_month"], schedule["interval_months"], allow_today=True
      )
      # Written only while the schedule is as this run read it: a "Skapa faktura nu" that claimed or recorded it since
      # billed the missed run, and "Ingen faktura skapades" over its record would invite a second click that bills the
      # next period early (accounted#213).
      written, error = await write_unless_run_since(
        sessions,
        schedule,
        {
          "next_run_date": rolled_next,
          "last_run_warning": (
            f"Ingen faktura skapades den {schedule['next_run_date']}. Nästa körning: {rolled_next}. "
            + 'Använd "Skapa faktura nu" om månadens faktura fortfarande behövs.'
          ),
        },
      )
      if error is not None:
        raise RuntimeError(f"failed to roll stale schedule forward: {error}")
      if not written:
        item_ctx.log.info("stale schedule not rolled: a run claimed or recorded it after this run read it")
        results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "claimed_by_concurrent_run"})
        return
      item_ctx.log.info("stale schedule rolled forward without sending", **{"from": schedule["next_run_date"], "to": rolled_next})
      results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "stale_rolled_forward"})
      return

    # 2. Due today but the chosen Stockholm hour hasn't arrived yet: a later run today picks it up.
    if current_hour < schedule["send_hour"]:
      results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "hour_not_reached"})
      return

    # 3. Idempotency fast path: the row we loaded already shows a run today.
    last_run_at = schedule.get("last_run_at")
    if last_run_at:
      last_run_day, _ = get_stockholm_date_hour(datetime.fromisoformat(last_run_at))
      if last_run_day >= today_stockholm:
        item_ctx.log.info("schedule already ran today; skipping")
        results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "already_ran_today"})
        return

    # A run of "Skapa faktura nu" on an earlier day that did not settle left the schedule for a person: run now, it would
    # bill the period beside an invoice that run may have made (accounted#213). From tomorrow step 1 says it.
    if held:
      results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "held_for_a_person"})
      return

    # Nothing is claimed near the limit: a run killed after its claim cannot give it back, and the schedule would wait for
    # a person. Not claimed, it is simply due again at the next hourly run.
    if _elapsed_ms(ctx) >= RUN_BUDGET_MS:
      nonlocal not_reached
      not_reached += 1
      results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "time_budget_reached"})
      return

    # Defence in depth (ASVS V2.3): the sandbox is resolved here too, not only at the service's email chokepoint. Read
    # before the claim: a failed read leaves nothing claimed, so the next hourly run retries.
    suppress_auto_send = False
    if schedule["auto_send"]:
      async with sessions() as session:
        suppress_auto_send = await onboarding_service.is_sandbox_company(session, schedule["company_id"])

    # 4. The run itself. A failure that left no invoice gives the claim back with the retry warning, so the hour after
    #    retries today; a deterministic error fails every retry and the stale roll then says no invoice was created.
    outcome = await run_recurring_schedule(
      sessions,
      schedule,
      now=now,
      suppress_auto_send=suppress_auto_send,
      next_run_date=compute_next_run_date(stockholm_today, schedule["day_of_month"], schedule["interval_months"]),
      given_back_warning=lambda reason: _retry_warning(today_stockholm, reason),
      log=item_ctx.log,
    )
    result = outcome.result
    if not outcome.claimed or result is None:
      item_ctx.log.info("schedule claimed by a concurrent run; skipping")
      results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "claimed_by_concurrent_run"})
      return

    results.append(
      {
        "scheduleId": schedule_id,
        "invoiceId": result.invoice_id,
        "invoiceNumber": result.invoice_number,
        "autoSent": result.auto_sent,
        "warning": result.warning,
      }
    )

  summary = await ctx.for_each("schedule", schedules, run_one)
  if not_reached > 0:
    ctx.log.error(
      "recurring invoice run stopped at its time budget; the schedules left are due at the next hourly run",
      error="recurring invoice run out of time",
      notReached=not_reached,
      dueCount=len(schedules),
    )
  ctx.log.info("recurring invoice cron summary", total=summary.total, succeeded=summary.succeeded, failed=summary.failed, notReached=not_reached)
  return RecurringRunSummary(
    success=True,
    total=summary.total,
    succeeded=summary.succeeded,
    failed=summary.failed,
    not_reached=not_reached,
    failures=summary.failures,
    results=results,
  )


@actor(actor_name="invoices.recurring", priority=TaskPriority.LOW, time_limit=RECURRING_TIME_LIMIT_MS, cron_trigger=crontab_trigger("0 * * * *"))
async def invoices_recurring() -> None:
  await run_recurring_invoices()


# ── pg_cron: redact_expired_invoice_delivery_pii ─────────────────────────────────────────────────────────────────


@with_cron_context("cron.invoice_delivery_pii_redaction")
async def run_invoice_delivery_pii_redaction(ctx: CronContext) -> int:
  """The pg_cron job `SELECT public.redact_expired_invoice_delivery_pii()` (daily 03:15 UTC): one statement over every
  company's expired deliveries, as the definer function ran it."""
  async with AsyncSessionMaker() as session:
    redacted = await redact_expired_invoice_delivery_pii(session)
    await session.commit()
  ctx.log.info("invoice delivery pii redaction summary", redacted=redacted)
  return redacted


@actor(actor_name="invoices.redact_expired_delivery_pii", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("15 3 * * *"))
async def invoices_redact_expired_delivery_pii() -> None:
  await run_invoice_delivery_pii_redaction()


# ── collections/ladder/cron and collections/sync/cron ────────────────────────────────────────────────────────────

COLLECTIONS_TIME_LIMIT_MS = 300_000


@with_cron_context("cron.collections_ladder")
async def run_collections_ladder(ctx: CronContext) -> dict[str, Any]:
  """Stage each enabled company's invoices of the day for review; nothing is handed over without a person."""
  summary = await run_ladder_cron(log=ctx.log, deadline_ms=ctx.started_at + LADDER_RUN_BUDGET_MS)
  ctx.log.info("collections ladder summary", **summary)
  return summary


@actor(actor_name="invoices.collections_ladder", priority=TaskPriority.LOW, time_limit=COLLECTIONS_TIME_LIMIT_MS, cron_trigger=crontab_trigger("15 6 * * *"))
async def invoices_collections_ladder() -> None:
  await run_collections_ladder()


@with_cron_context("cron.collections_sync")
async def run_collections_sync_cron(ctx: CronContext) -> dict[str, Any]:
  """Poll the provider for activations, cases, collected payments and payouts, and drain the reports to it."""
  summary = await run_collections_sync(started_at_ms=ctx.started_at)
  ctx.log.info("collections sync summary", **summary)
  return summary


@actor(actor_name="invoices.collections_sync", priority=TaskPriority.LOW, time_limit=COLLECTIONS_TIME_LIMIT_MS, cron_trigger=crontab_trigger("*/10 * * * *"))
async def invoices_collections_sync() -> None:
  await run_collections_sync_cron()


# ── what a request schedules (collection_forward_hook, collections_sweep_hook) ──────────────────────────────────────────────

FORWARD_DRAIN_BUDGET_MS = 60_000
BANK_INGEST_SWEEP_BUDGET_MS = 60_000

_forward_hook_log = structlog.get_logger("collections/forward-hook")
_sweep_hook_log = structlog.get_logger("collections/sweep-hook")


async def drain_company_forwards(company_id: str) -> None:
  """Report the company's waiting forwards. Never raises: the sync cron retries what it leaves."""
  try:
    async with _company_session(company_id) as session:
      await drain_collection_forwards(ForwardDrainDeps(session=session, budget_ms=FORWARD_DRAIN_BUDGET_MS), company_id=company_id)
  except Exception as error:
    _forward_hook_log.warning("collection forward drain after the request failed; the sync cron retries", companyId=company_id, error=failure_text(error))


@actor(actor_name=FORWARD_DRAIN_ACTOR, priority=TaskPriority.HIGH, time_limit=COLLECTIONS_TIME_LIMIT_MS, max_retries=0)
async def invoices_collection_forward_drain(company_id: str) -> None:
  await drain_company_forwards(company_id)


async def sweep_imported_rows(company_id: str, transaction_ids: list[str]) -> None:
  """Check the imported bank rows against the company's collection cases. Never raises: the nightly sweep repeats it."""
  try:
    async with _company_session(company_id) as session:
      await sweep_collection_payments(SweepDeps(session=session, budget_ms=BANK_INGEST_SWEEP_BUDGET_MS), company_id=company_id, transaction_ids=transaction_ids)
  except Exception as error:
    _sweep_hook_log.warning("collection sweep after the bank ingest failed; the nightly sweep repeats it", companyId=company_id, error=failure_text(error))


@actor(actor_name=SWEEP_ACTOR, priority=TaskPriority.HIGH, time_limit=COLLECTIONS_TIME_LIMIT_MS, max_retries=0)
async def invoices_collection_sweep(company_id: str, transaction_ids: list[str]) -> None:
  await sweep_imported_rows(company_id, transaction_ids)


# ── reminders/batch/cron ─────────────────────────────────────────────────────────────────────────────────────────

REMINDERS_TIME_LIMIT_MS = 300_000

# No company and no automatic reminder is started this long into the run. What is in flight then (one company's reading of its
# overdue invoices, or one reminder with its bank check and its mail) has the rest of the time limit to finish in.
REMINDERS_RUN_BUDGET_MS = 200_000


@with_cron_context("cron.reminder_batch")
async def run_reminders_batch(ctx: CronContext) -> dict[str, Any]:
  """For each company with reminders on, withdraw its batch left pending for 72 hours (or of a company that turned reminders
  off) and stage today's reminders as one pending operation, which an owner or administrator approves in Att göra. For a
  company that turned automatic sending on, the reminders whose bank check passed go out from here without approval. A no-op
  while REMINDERS_SENDING_ENABLED is off."""
  summary = await run_reminder_batch_cron(log=ctx.log, deadline_ms=ctx.started_at + REMINDERS_RUN_BUDGET_MS)
  ctx.log.info("reminder batch summary", **summary)
  return summary


@actor(actor_name="invoices.reminders_batch", priority=TaskPriority.LOW, time_limit=REMINDERS_TIME_LIMIT_MS, cron_trigger=crontab_trigger("45 6 * * *"))
async def invoices_reminders_batch() -> None:
  await run_reminders_batch()
