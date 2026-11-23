"""Invoicing's worker jobs (invoicing.api.02).

The invoice reminder job replaces GET/POST /api/invoices/reminders/cron (PLAN 4.5). Accounted gated it behind
REMINDERS_SENDING_ENABLED (off since May 2026) and had it unscheduled (no vercel.json entry since PR #559), with POST as
the secret-bearing operator's manual trigger. The actor therefore has no cron trigger: an operator enqueues it. While
the flag is off it does nothing; the route's 503 `{disabled: true}` is the summary it returns. A refused run (no email
service) raises, so the worker records the failure, where the route answered INVOICE_SEND_EMAIL_NOT_CONFIGURED.

The recurring invoice job replaces GET/POST /api/invoices/recurring/cron: hourly at the top of the hour (UTC), as
vercel.json ran it. Each schedule is worked in its own sessions, one per write the route made over PostgREST, so a
claim commits before the spawn and a failed spawn can release it.

The delivery PII redaction job replaces Accounted's pg_cron job `SELECT public.redact_expired_invoice_delivery_pii()`
(daily 03:15 UTC; invoicing.api.06).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.cron_context import CronContext, CronFailure, CronItemContext, with_cron_context
from api.common.db import DBContext, set_session_context
from api.invoices import recurring_schedule_service, reminders_enabled
from api.invoices import service as invoices_service
from api.invoices.delivery_evidence import redact_expired_invoice_delivery_pii
from api.invoices.insert_row import update_returning
from api.invoices.recurring_placeholders import advance_period_start
from api.invoices.recurring_run_date import get_stockholm_date_hour
from api.invoices.recurring_schedule_service import compute_next_run_date, roll_next_run_date_forward
from api.mailer.service import get_email_service
from api.onboarding import service as onboarding_service
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger


class EmailServiceNotConfiguredError(RuntimeError):
  """INVOICE_SEND_EMAIL_NOT_CONFIGURED: the run is refused before any reminder is processed."""


@dataclass(slots=True)
class ReminderRunSummary:
  disabled: bool = False
  success: bool = False
  processed: int = 0
  sent: int = 0
  failed: int = 0
  results: list[dict[str, Any]] = field(default_factory=list)


@with_cron_context("cron.invoice_reminders")
async def send_invoice_reminders(ctx: CronContext) -> ReminderRunSummary:
  if not reminders_enabled.REMINDERS_SENDING_ENABLED:
    ctx.log.info("invoice reminders feature is disabled; skipping run")
    return ReminderRunSummary(disabled=True)

  if not get_email_service().is_configured():
    ctx.log.error("email service not configured; skipping reminder run")
    raise EmailServiceNotConfiguredError("INVOICE_SEND_EMAIL_NOT_CONFIGURED")

  result = await invoices_service.process_overdue_reminders()
  ctx.log.info("reminder cron summary", processed=result["processed"], sent=result["sent"], failed=result["failed"])
  return ReminderRunSummary(
    success=True,
    processed=result["processed"],
    sent=result["sent"],
    failed=result["failed"],
    results=[
      {
        "invoiceNumber": r.get("invoiceNumber"),
        "reminderLevel": r.get("reminderLevel"),
        "success": r.get("success"),
        **({"error": r["error"]} if r.get("error") is not None else {}),
      }
      for r in result["results"]
    ],
  )


@actor(actor_name="invoices.reminders", priority=TaskPriority.LOW)
async def invoices_reminders() -> None:
  await send_invoice_reminders()


# ── recurring/cron ───────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class RecurringRunSummary:
  success: bool
  total: int
  succeeded: int
  failed: int
  failures: list[CronFailure]
  results: list[dict[str, Any]]


_DUE_SCHEDULES = """
  SELECT s.*, COALESCE((SELECT json_agg(to_jsonb(it) ORDER BY it.sort_order, it.created_at, it.id) FROM recurring_invoice_schedule_items it
                         WHERE it.schedule_id = s.id), '[]'::json) AS items
    FROM recurring_invoice_schedules s
   WHERE s.status = 'active' AND s.next_run_date <= CAST(CAST(:today AS text) AS date)
"""


def now_utc() -> datetime:
  """The run's instant (`new Date()`); tests pin it."""
  return datetime.now(UTC)


@asynccontextmanager
async def _company_session(company_id: Any) -> AsyncIterator[AsyncSession]:
  async with AsyncSessionMaker() as session:
    await set_session_context(session, DBContext(company_id=UUID(str(company_id)), actor_type="cron"))
    yield session


async def _update_schedule(schedule: dict[str, Any], fields: dict[str, Any], extra_where: dict[str, Any] | None = None) -> list[dict[str, Any]]:
  """One committed `.update(fields).eq('id').eq('company_id')[...].select('id')` on the schedule."""
  async with _company_session(schedule["company_id"]) as session:
    rows = await update_returning(
      session, "recurring_invoice_schedules", fields, {"id": schedule["id"], "company_id": schedule["company_id"], **(extra_where or {})}, "id"
    )
    await session.commit()
    return rows


@with_cron_context("cron.recurring_invoices")
async def run_recurring_invoices(ctx: CronContext) -> RecurringRunSummary:
  """Users pick a send hour in Swedish local time (send_hour, Europe/Stockholm). Hourly, each active schedule due
  today sends once that hour has arrived. Never for a date in the past: a stale schedule rolls forward to its next
  occurrence WITHOUT generating anything. Paused schedules are ignored. A failure on one schedule never blocks the rest;
  on failure next_run_date stays so a later run retries."""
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

  async def run_one(schedule: dict[str, Any], item_ctx: CronItemContext) -> None:
    schedule_id = str(schedule["id"])
    # 1. Missed a prior day: never send for the past. Roll forward on the schedule's own month grid (anchored on the
    #    missed date, so a quarterly schedule keeps its phase) without generating, and surface the skip.
    if schedule["next_run_date"] < today_stockholm:
      rolled_next = roll_next_run_date_forward(
        schedule["next_run_date"], stockholm_today, schedule["day_of_month"], schedule["interval_months"], allow_today=True
      )
      try:
        await _update_schedule(
          schedule,
          {
            "next_run_date": rolled_next,
            "last_run_warning": (
              f"Ingen faktura skapades den {schedule['next_run_date']}. Nästa körning: {rolled_next}. "
              + 'Använd "Skapa faktura nu" om månadens faktura fortfarande behövs.'
            ),
          },
        )
      except Exception as e:
        raise RuntimeError(f"failed to roll stale schedule forward: {e}") from e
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

    # 4. Atomic claim: compare-and-set last_run_at from the value we read, so an overlapping run matches zero rows.
    claim_ts = now
    gate = "last_run_at = CAST(:prev AS timestamptz)" if last_run_at else "last_run_at IS NULL"
    try:
      async with _company_session(schedule["company_id"]) as session:
        claimed = (
          await session.execute(
            text(
              f"UPDATE recurring_invoice_schedules SET last_run_at = :ts WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND {gate} RETURNING id"
            ),
            {"ts": claim_ts, "id": schedule_id, "c": str(schedule["company_id"]), **({"prev": last_run_at} if last_run_at else {})},
          )
        ).all()
        await session.commit()
    except Exception as e:
      raise RuntimeError(f"failed to claim schedule for today: {e}") from e
    if not claimed:
      item_ctx.log.info("schedule claimed by a concurrent cron run; skipping")
      results.append({"scheduleId": schedule_id, "skipped": True, "skipReason": "claimed_by_concurrent_run"})
      return

    # 5. Spawn the invoice. On a throw, release the claim (restore the prior last_run_at) so a later run retries
    #    today, and persist the failure as the schedule's warning.
    async with _company_session(schedule["company_id"]) as session:
      # Defence in depth (ASVS V2.3): the sandbox is resolved here too, not only at the service's email chokepoint.
      suppress_auto_send = await onboarding_service.is_sandbox_company(session, schedule["company_id"]) if schedule["auto_send"] else False
      try:
        result = await recurring_schedule_service.execute_recurring_schedule(session, schedule, now, suppress_auto_send=suppress_auto_send)
      except Exception as err:
        # What the spawn already wrote stays, as each of its PostgREST writes did (a soft-cancelled numbered invoice).
        try:
          await session.commit()
        except Exception:
          await session.rollback()
        reason = str(err)[:300]
        await _update_schedule(
          schedule,
          {
            "last_run_at": last_run_at,
            "last_run_warning": f"Körningen {today_stockholm} misslyckades: {reason}. Nytt försök görs automatiskt varje timme idag.",
          },
          {"last_run_at": claim_ts},
        )
        raise
      await session.commit()

    fields: dict[str, Any] = {
      "next_run_date": compute_next_run_date(stockholm_today, schedule["day_of_month"], schedule["interval_months"]),
      "last_run_at": now,
      "last_invoice_id": result.invoice_id,
      "last_run_warning": result.warning,
      "generated_count": schedule["generated_count"] + 1,
    }
    # The invoice just billed this period: point the schedule at the next one.
    if schedule.get("period_start"):
      fields["period_start"] = advance_period_start(schedule["period_start"], schedule.get("interval_months") or 1)
    try:
      await _update_schedule(schedule, fields)
    except Exception as update_error:
      # The invoice exists. Not marking the schedule as ran would spawn a duplicate tomorrow: surface it loudly.
      item_ctx.log.error(  # noqa: TRY400 - log.error(err), as the TS did
        "invoice created but failed to update schedule: manual cleanup may be needed",
        error=repr(update_error),
        scheduleId=schedule_id,
        invoiceId=result.invoice_id,
      )
      raise RuntimeError(f"schedule update failed after invoice {result.invoice_id} created: {update_error}") from update_error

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
  ctx.log.info("recurring invoice cron summary", total=summary.total, succeeded=summary.succeeded, failed=summary.failed)
  return RecurringRunSummary(success=True, total=summary.total, succeeded=summary.succeeded, failed=summary.failed, failures=summary.failures, results=results)


@actor(actor_name="invoices.recurring", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 * * * *"))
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
