"""Invoicing's worker jobs (invoicing.api.02).

The invoice reminder job replaces GET/POST /api/invoices/reminders/cron (PLAN 4.5). Accounted gated it behind
REMINDERS_SENDING_ENABLED (off since May 2026) and had it unscheduled (no vercel.json entry since PR #559), with POST as
the secret-bearing operator's manual trigger. The actor therefore has no cron trigger: an operator enqueues it. While
the flag is off it does nothing; the route's 503 `{disabled: true}` is the summary it returns. A refused run (no email
service) raises, so the worker records the failure, where the route answered INVOICE_SEND_EMAIL_NOT_CONFIGURED.
"""

from dataclasses import dataclass, field
from typing import Any

from api.common.cron_context import CronContext, with_cron_context
from api.invoices import reminders_enabled
from api.invoices import service as invoices_service
from api.mailer.service import get_email_service
from api.worker import TaskPriority, actor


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
