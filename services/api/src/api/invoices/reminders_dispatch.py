"""Send one reminder, the only path that does (src/lib/reminders/dispatch.ts, accounted#104). Every caller, the daily batch's
commit, the automatic batch and a pick on the invoice page, comes through here, and every send re-decides from fresh facts:

1. The product switch, then the company: never an archived, reset or sandbox company, and the ladder only where the company
   turned reminders on (a manual pick needs only the product switch).
2. The policy (reminders_policy) must still say this level today: a batch approved yesterday sends nothing when the invoice
   was paid since. Automatic mode sends only for an invoice issued and delivered from Fortknox; any other waits for a person's
   approval.
3. The bank check: a possible payment in the bank stops it; a bank not synced in 24 hours stops it unless a person approved it
   with that shown (never in automatic mode).
4. The row is reserved before the send: one row per invoice and level, so a second attempt finds it and sends nothing. The one
   exception is a row whose send the provider refused (nothing went out): it is taken back, compare-and-set, for this attempt.
5. Sent or failed is recorded on the row, with whether a failure's outcome is unknown. Unknown stops the ladder for a person to
   look; a send interrupted before anything was recorded leaves the row reserved, and the daily run sweeps it to failed, unknown
   (reminders_gather). Each attempt carries its own idempotency key, so the provider never sends one attempt twice.

Accounted's statements each committed on their own: the reservation and what the send left are committed here at once (`land`),
and each read or write that may fail runs in a savepoint, so the session stays usable for the caller's next invoice. Nothing
sends while the product switch is off.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code
from api.common.dates import add_days_iso, days_between_iso, today_iso_stockholm
from api.invoices.archived_invoice_pdf import ArchivedInvoicePdf, load_archived_invoice_pdf
from api.invoices.collections_rows import Row, failure_text, insert_row, update_rows
from api.invoices.collections_service_deps import land
from api.invoices.email_recipients import resolve_invoice_email_recipients, resolve_invoice_reply_to
from api.invoices.reminders_bank import check_reminder_bank
from api.invoices.reminders_channel import ReminderChannel, ReminderChannelError, ReminderMessage
from api.invoices.reminders_enabled import reminders_active_for, reminders_sending_enabled
from api.invoices.reminders_facts import ReminderContext, load_reminder_context
from api.invoices.reminders_policy import ReminderLevel, ReminderSkipReason, decide_reminder, reminder_schedule, sends_automatically
from api.invoices.reminders_templates import FINAL_REMINDER_PAY_WITHIN_DAYS, render_reminder_email
from api.logging import Logger
from api.mailer.brand_sender import get_base_url_for_company, get_sender_for_company
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.service import EmailAttachment, EmailFrom
from api.models.invoicing import InvoiceReminder

_log = structlog.get_logger("reminders/dispatch")

type ReminderMode = Literal["approved", "automatic", "manual"]

# Why a reminder was not sent: a policy reason, or one this path adds.
type DispatchSkipReason = (
  ReminderSkipReason
  | Literal["sending_off", "company_inactive", "reminders_off", "changed", "possible_payment", "bank_not_fresh", "already_sent"]
  # Automatic mode only, so never the answer to a person's pick: the invoice was not issued and delivered from Fortknox, and a
  # person approves it (the daily run stages it).
  | Literal["needs_person"]
)

type DispatchReminderOutcome = dict[str, Any]
"""{status: 'sent', reminderId, level, providerMessageId, recorded}, {status: 'skipped', reason} or {status: 'failed',
reminderId, code, outcomeUnknown}. `recorded` is False when the send went out but the row could not be marked sent: it stays
reserved, which stops the ladder."""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class ReminderSender:
  """From identity: the company's own verified sender and the brand's address."""

  from_: EmailFrom | None = None
  from_address: str | None = None


def _skipped(reason: DispatchSkipReason) -> DispatchReminderOutcome:
  return {"status": "skipped", "reason": reason}


async def _default_sender(session: AsyncSession, company_id: UUID, company_name: str | None) -> ReminderSender:
  own = await resolve_invoice_sender(session, company_id, company_name)
  brand = await get_sender_for_company(company_id)
  return ReminderSender(from_=EmailFrom(name=own.name, address=own.address) if own else None, from_address=brand.from_address)


async def _archived_pdf(session: AsyncSession, company_id: UUID, invoice_id: UUID | str, actor_user_id: UUID | str, log: Logger) -> EmailAttachment | None:
  """The archived copy the customer was first emailed, read for the person the reminder is sent for."""
  archive = await load_archived_invoice_pdf(session, company_id, invoice_id, log, service_actor_user_id=actor_user_id)
  return EmailAttachment(filename=archive.filename, content=archive.content) if isinstance(archive, ArchivedInvoicePdf) else None


@dataclass(frozen=True, slots=True)
class _Attempt:
  """What a send is made of, decided and read before its row is reserved: a read that fails there leaves no row behind to stop
  the ladder."""

  ctx: ReminderContext
  customer: Row
  level: ReminderLevel
  today: str
  base_url: str
  sender: ReminderSender
  reply_to: str | None
  recipients: Mapping[str, list[str]]


async def _reserve(session: AsyncSession, company_id: UUID, invoice_id: UUID | str, level: ReminderLevel, attempt: Mapping[str, Any]) -> Row | None:
  """The row this attempt sends under, or None when the level is on record and may not go again. A new level is inserted; the
  unique (invoice, level) index refuses a second. A row whose send the provider refused (failed, outcome known) is taken back
  instead, by an update that matches it once, so two attempts never both send."""
  key = {"invoice_id": str(invoice_id), "company_id": str(company_id), "reminder_level": level}
  try:
    async with session.begin_nested():
      return await insert_row(session, InvoiceReminder, {**attempt, **key})
  except IntegrityError as error:
    if pg_error_code(error) != "23505":
      raise
  async with session.begin_nested():
    retaken = await update_rows(
      session,
      InvoiceReminder,
      {**attempt, "failed_at": None, "error_code": None, "outcome_unknown": None},
      InvoiceReminder.company_id == company_id,
      InvoiceReminder.invoice_id == UUID(str(invoice_id)),
      InvoiceReminder.reminder_level == level,
      InvoiceReminder.status == "failed",
      InvoiceReminder.outcome_unknown.is_(False),
    )
  return retaken[0] if retaken else None


async def _record(session: AsyncSession, company_id: UUID, reminder_id: str, values: Mapping[str, Any]) -> Exception | None:
  """Write what became of the attempt on its row, committed at once; the error when that failed."""
  try:
    async with session.begin_nested():
      await update_rows(session, InvoiceReminder, values, InvoiceReminder.id == UUID(reminder_id), InvoiceReminder.company_id == company_id)
    await land(session)
  except Exception as error:
    return error
  return None


async def dispatch_reminder(
  session: AsyncSession,
  *,
  company_id: UUID,
  invoice_id: UUID | str,
  actor_user_id: UUID | str,
  mode: ReminderMode,
  channel: ReminderChannel,
  level: ReminderLevel | None = None,
  bank_attested: bool = False,
  now: Callable[[], datetime] | None = None,
  sending_enabled: bool | None = None,
  base_url: Callable[[UUID], Awaitable[str]] = get_base_url_for_company,
  sender: Callable[[AsyncSession, UUID, str | None], Awaitable[ReminderSender]] = _default_sender,
  invoice_pdf: Callable[[AsyncSession, UUID, UUID | str, UUID | str, Logger], Awaitable[EmailAttachment | None]] = _archived_pdf,
  log: Logger | None = None,
) -> DispatchReminderOutcome:
  """dispatchReminder. `level` is the one the batch or the person approved: a different decision today skips as changed; a pick may
  leave it out, and the level the policy decides is sent. `actor_user_id` is recorded on the row: who approved, picked, or turned
  automatic sending on. `bank_attested`: a person saw that the bank was not synced in 24 hours and approved anyway. Raises
  ReminderInvoiceNotFoundError."""
  log = log or _log
  sending = reminders_sending_enabled() if sending_enabled is None else sending_enabled
  if not sending:
    return _skipped("sending_off")
  at = now() if now else datetime.now(UTC)

  async with session.begin_nested():
    prepared = await _prepare(
      session, company_id, invoice_id, mode=mode, level=level, bank_attested=bank_attested, at=at, sending=sending, base_url=base_url, sender=sender
    )
  if not isinstance(prepared, _Attempt):
    return prepared
  # The one place a second send of this level is refused.
  reminder = await _reserve(
    session,
    company_id,
    invoice_id,
    prepared.level,
    {
      "user_id": str(actor_user_id),
      "email_to": ", ".join(prepared.recipients["to"]),
      "mode": mode,
      "status": "reserved",
      "reserved_at": at,
    },
  )
  if reminder is None:
    return _skipped("already_sent")
  await land(session)
  return await _send(session, company_id, invoice_id, actor_user_id, prepared, reminder, channel=channel, at=at, invoice_pdf=invoice_pdf, log=log)


async def _prepare(
  session: AsyncSession,
  company_id: UUID,
  invoice_id: UUID | str,
  *,
  mode: ReminderMode,
  level: ReminderLevel | None,
  bank_attested: bool,
  at: datetime,
  sending: bool,
  base_url: Callable[[UUID], Awaitable[str]],
  sender: Callable[[AsyncSession, UUID, str | None], Awaitable[ReminderSender]],
) -> _Attempt | DispatchReminderOutcome:
  today = today_iso_stockholm(at)
  # 1. May this company remind anyone.
  ctx = await load_reminder_context(session, company_id, invoice_id)
  company = ctx.company
  if ctx.company_inactive:
    return _skipped("company_inactive")
  if mode != "manual" and not reminders_active_for(company.get("send_invoice_reminders"), sending):
    return _skipped("reminders_off")

  # 2. Does the policy still say this level today.
  decision = decide_reminder(
    today=today,
    schedule=reminder_schedule(company),
    enabled_at=company.get("reminders_enabled_at"),
    invoice=ctx.facts,
    history=ctx.history,
    picked=mode == "manual",
  )
  if decision["kind"] == "skip":
    return _skipped(decision["reason"])
  if level is not None and decision["level"] != level:
    return _skipped("changed")
  if mode == "automatic" and not sends_automatically(ctx.facts):
    return _skipped("needs_person")
  # The policy has refused a missing address already; this narrows the types.
  customer, recipient = ctx.customer, ctx.facts.recipient
  if customer is None or recipient is None:
    return _skipped("no_email")

  # 3. The bank.
  bank = (await check_reminder_bank(session, ctx, company_id=company_id, today=today, now=at))["outcome"]
  if bank == "candidates":
    return _skipped("possible_payment")
  if bank != "pass" and (mode == "automatic" or not bank_attested):
    return _skipped("bank_not_fresh")

  # 4. What the mail needs from the database.
  return _Attempt(
    ctx=ctx,
    customer=customer,
    level=decision["level"],
    today=today,
    base_url=await base_url(company_id),
    sender=await sender(session, company_id, company.get("company_name")),
    reply_to=resolve_invoice_reply_to(company),
    recipients=resolve_invoice_email_recipients(  # type: ignore[arg-type]
      to=recipient,
      configured_cc=company.get("invoice_email_cc_addresses"),
      configured_bcc=company.get("invoice_email_bcc_addresses"),
      customer_cc=customer.get("invoice_email_cc_addresses"),
      customer_bcc=customer.get("invoice_email_bcc_addresses"),
    ),
  )


async def _send(
  session: AsyncSession,
  company_id: UUID,
  invoice_id: UUID | str,
  actor_user_id: UUID | str,
  attempt: _Attempt,
  reminder: Row,
  *,
  channel: ReminderChannel,
  at: datetime,
  invoice_pdf: Callable[[AsyncSession, UUID, UUID | str, UUID | str, Logger], Awaitable[EmailAttachment | None]],
  log: Logger,
) -> DispatchReminderOutcome:
  """Render, send, record."""
  ctx, reminder_id = attempt.ctx, reminder["id"]

  async def failed(failure: ReminderChannelError, subject: str | None) -> DispatchReminderOutcome:
    # Unrecorded, the row stays reserved: the ladder stops until the daily run sweeps it to failed with an unknown outcome.
    values = {"status": "failed", "failed_at": at, "error_code": failure.code, "subject": subject, "outcome_unknown": failure.outcome_unknown}
    if error := await _record(session, company_id, reminder_id, values):
      log.error("reminder failure not recorded", reminderId=reminder_id, reason=failure_text(error))
    log.warning("reminder send failed", reminderId=reminder_id, code=failure.code, outcomeUnknown=failure.outcome_unknown)
    return {"status": "failed", "reminderId": reminder_id, "code": failure.code, "outcomeUnknown": failure.outcome_unknown}

  try:
    mail = render_reminder_email(
      level=attempt.level,
      invoice=ctx.invoice,
      customer=attempt.customer,
      company=ctx.company,
      amount=ctx.amount,
      remaining=ctx.facts.remaining,
      pay_by=add_days_iso(attempt.today, FINAL_REMINDER_PAY_WITHIN_DAYS),
      overdue_days=days_between_iso(ctx.invoice["due_date"], attempt.today),
      action_url=f"{attempt.base_url}/invoice-action/{reminder['action_token']}",
      reply_to=attempt.reply_to,
    )
  except Exception as error:
    log.warning("reminder not rendered", reminderId=reminder_id, reason=failure_text(error))
    # Nothing went out: a known outcome, so the next attempt takes the row back.
    return await failed(ReminderChannelError("RENDER_ERROR", outcome_unknown=False), None)

  # The invoice itself rides along when the archive has it. Without it the reminder still carries the amount and the payment
  # rows, so it goes anyway.
  pdf: EmailAttachment | None = None
  try:
    async with session.begin_nested():
      pdf = await invoice_pdf(session, company_id, invoice_id, actor_user_id, log)
  except Exception as error:
    log.warning("reminder goes without the invoice PDF", reminderId=reminder_id, reason=failure_text(error))

  message = ReminderMessage(
    company_id=str(company_id),
    to=attempt.recipients["to"],
    cc=attempt.recipients["cc"],
    bcc=attempt.recipients["bcc"],
    reply_to=attempt.reply_to,
    from_name=ctx.company.get("company_name") or "",
    from_=attempt.sender.from_,
    from_address=attempt.sender.from_address,
    subject=mail.subject,
    html=mail.html,
    text=mail.text,
    attachments=[EmailAttachment(filename=pdf.filename, content=pdf.content, content_type="application/pdf")] if pdf else [],
    # This attempt's own key: a row taken back after a refusal is a new attempt, and the provider would answer a reused key with
    # the old refusal (or a conflict, the body having changed).
    idempotency_key=f"reminder-{reminder_id}-{(at - _EPOCH) // timedelta(milliseconds=1)}",
  )
  try:
    receipt = await channel.send(message)
  except ReminderChannelError as error:
    return await failed(error, mail.subject)
  except Exception as error:
    log.warning("reminder channel raised", reminderId=reminder_id, reason=failure_text(error))
    return await failed(ReminderChannelError("SEND_ERROR", outcome_unknown=True), mail.subject)

  provider = {"provider": receipt.provider, "provider_message_id": receipt.provider_message_id}
  unrecorded = await _record(session, company_id, reminder_id, {"status": "sent", "sent_at": at, "subject": mail.subject, **provider})
  if unrecorded:
    log.error("reminder sent but not recorded as sent", reminderId=reminder_id, reason=failure_text(unrecorded))
    # The mail went out: keep at least the provider's id on the row, so the answer link in it opens (reminder_answer) and a
    # bounce for it can be recorded.
    if no_id := await _record(session, company_id, reminder_id, provider):
      log.error("sent reminder has no provider id on record", reminderId=reminder_id, reason=failure_text(no_id))
  return {
    "status": "sent",
    "reminderId": reminder_id,
    "level": attempt.level,
    "providerMessageId": receipt.provider_message_id,
    "recorded": unrecorded is None,
  }
