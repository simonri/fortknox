"""Commit an approved daily reminder batch (src/lib/reminders/batch-commit.ts). Runs only from the staged-operation commit after an
owner or administrator approved the batch in the web UI: the type is web-only, and reminder_batch_approval_refusal is asked
before the operation is claimed.

The staged items less the ones taken out are sent one by one through dispatch_reminder, the only send path, which decides each
invoice again from fresh facts and checks the bank again. An item whose bank was not synced when the batch was gathered goes
out because the approver saw that in the review and approved it (bank_attested); a possible payment found now still stops it.
Idempotent per invoice and level (dispatch reserves one invoice_reminders row per level), so a commit that runs again after a
crash sends nothing twice."""

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.service import is_company_admin
from api.common.structured_errors import get_error_entry
from api.common.zod import safe_parse
from api.invoices import reminders_dispatch
from api.invoices.collections_batch_removals import load_batch_removals
from api.invoices.collections_rows import failure_text, read_row
from api.invoices.reminders_batch import (
  REMINDER_BATCH_ITEM_KIND,
  ReminderBatchCommitResult,
  ReminderBatchParamsSchema,
  ReminderBatchSkipReason,
  remaining_reminder_items,
)
from api.invoices.reminders_channel import ReminderChannel
from api.invoices.reminders_email_channel import create_email_reminder_channel
from api.invoices.reminders_enabled import reminders_active_for
from api.logging import Logger
from api.mailer.service import get_email_service

_log = structlog.get_logger("reminders/batch-commit")


class ReminderBatchApprovalRefusal(TypedDict):
  code: str
  status: int
  messageSv: str


def _refusal(code: str, status: int) -> ReminderBatchApprovalRefusal:
  entry = get_error_entry(code)
  return {"code": code, "status": status, "messageSv": entry.message_sv if entry else code}


async def reminder_batch_approval_refusal(
  session: AsyncSession,
  company_id: UUID,
  *,
  is_admin: Callable[[AsyncSession, UUID], Awaitable[bool]] = is_company_admin,
  sending_enabled: bool | None = None,
) -> ReminderBatchApprovalRefusal | None:
  """Asked before the batch is claimed, so a refused batch stays pending: the approver must be the company's owner or an
  administrator, and reminders must still be on (the company's switch and the product's)."""
  if not await is_admin(session, company_id):
    return _refusal("COLLECTION_BATCH_ADMIN_ONLY", 403)
  settings = await read_row(session, "SELECT send_invoice_reminders FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=str(company_id))
  on = reminders_active_for(settings["send_invoice_reminders"] if settings else None, sending_enabled)
  return None if on else _refusal("REMINDERS_OFF", 409)


class CommitReminderBatchOutcome(TypedDict):
  ok: bool
  data: NotRequired[ReminderBatchCommitResult]
  code: NotRequired[str]
  status: NotRequired[int]
  message: NotRequired[str]


def reminder_skip_reason(outcome: Mapping[str, Any]) -> ReminderBatchSkipReason:
  """The one reason a dispatch outcome other than sent reads as in the result."""
  if outcome["status"] == "failed":
    return "failed"
  match outcome["reason"]:
    case "paid":
      return "paid"
    case "possible_payment" | "bank_not_fresh":
      return "bank"
    case _:
      # Credited, answered by the customer, already sent, turned off since the morning: the invoice is no longer what was
      # approved.
      return "changed"


async def commit_reminder_daily_batch(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  operation_id: Any,
  params: Any,
  channel: ReminderChannel | None = None,
  now: Callable[[], datetime] | None = None,
  sending_enabled: bool | None = None,
  log: Logger | None = None,
) -> CommitReminderBatchOutcome:
  """commitReminderDailyBatch. One item's failure never stops the others."""
  parsed = safe_parse(ReminderBatchParamsSchema, params)
  if not parsed.success:
    return {"ok": False, "code": "VALIDATION_ERROR", "status": 422, "message": "Omgången kunde inte läsas."}
  batch: ReminderBatchParamsSchema = parsed.data
  log = log or _log
  channel = channel or create_email_reminder_channel(get_email_service())

  # Read after the claim: nothing can be taken out once the batch is committing.
  removals = await load_batch_removals(session, company_id, operation_id)
  removed = {r["invoice_id"] for r in removals if r["kind"] == REMINDER_BATCH_ITEM_KIND}
  result: ReminderBatchCommitResult = {"batch_date": batch.batch_date, "sent": [], "skipped": [], "sent_count": 0, "skipped_count": 0}
  for item in remaining_reminder_items(batch.items, removed):
    try:
      outcome = await reminders_dispatch.dispatch_reminder(
        session,
        company_id=company_id,
        invoice_id=item.invoice_id,
        level=item.level,
        actor_user_id=user_id,
        mode="approved",
        # The review showed this item's bank as unchecked, and the person approved it.
        bank_attested=item.bank != "fresh",
        channel=channel,
        now=now,
        sending_enabled=sending_enabled,
        log=log,
      )
    except Exception as error:
      log.exception("reminder batch item failed", operationId=str(operation_id), invoiceId=item.invoice_id, reason=failure_text(error))
      result["skipped"].append({"invoice_id": item.invoice_id, "reason": "error", "code": "INTERNAL_ERROR"})
      continue
    if outcome["status"] == "sent":
      result["sent"].append({"invoice_id": item.invoice_id, "level": item.level, "reminder_id": outcome["reminderId"]})
    else:
      code = outcome["code"] if outcome["status"] == "failed" else outcome["reason"]
      result["skipped"].append({"invoice_id": item.invoice_id, "reason": reminder_skip_reason(outcome), "code": code})
  result["sent_count"], result["skipped_count"] = len(result["sent"]), len(result["skipped"])
  log.info("reminder batch committed", operationId=str(operation_id), sent=result["sent_count"], skipped=result["skipped_count"])
  return {"ok": True, "data": result}
