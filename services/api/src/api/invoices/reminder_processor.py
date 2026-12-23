"""Overdue invoice reminders (port of src/lib/invoices/reminder-processor.ts): pick the reminder level each overdue
faktura is due for, book the lagstadgad påminnelseavgift, record the invoice_reminders row and mail the reminder.

Accounted ran this with a service-role client across every company. Here the candidate read is one cross-company
statement on a session without a company context (as the recurring invoice job reads its due schedules), and each
invoice is worked in a session scoped to its company. The fee voucher and the reminder row are committed before the
mail goes out: the mailed action link must name a row that exists, as each PostgREST write committed on its own.

Nothing calls it: Accounted deleted the sender and its cron route (d1fdf1559), and the job went with invoicing.delta.04.
"""

import math
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import reminder_fee_entries
from api.bookkeeping.rows import pg_row
from api.common.db import DBContext, set_session_context
from api.invoices.email_recipients import resolve_invoice_reply_to
from api.invoices.late_payment_interest import calculate_late_payment_interest
from api.invoices.payment_accounts import has_usable_invoice_payment_account, resolve_invoice_payment_account
from api.mailer import brand_sender, invoice_sender
from api.mailer.reminder_templates import (
  ReminderDaysConfig,
  ReminderEmailData,
  generate_reminder_email_html,
  generate_reminder_email_subject,
  generate_reminder_email_text,
  get_reminder_days_config,
  reminder_principal,
)
from api.mailer.service import SendEmailOptions, get_email_service
from api.money import js_round2
from api.worker import AsyncSessionMaker

_log = structlog.get_logger("reminder-processor")

type ReminderLevel = Literal[1, 2, 3]
type Row = Mapping[str, Any]

_ACTIVE_STATUSES = ("sent", "overdue")


class ReminderResult(TypedDict, total=False):
  invoiceId: str
  invoiceNumber: str
  customerEmail: str
  reminderLevel: ReminderLevel
  success: bool
  error: str | None


class ProcessRemindersResult(TypedDict):
  processed: int
  sent: int
  failed: int
  results: list[ReminderResult]


@dataclass(frozen=True, slots=True)
class ReminderSurcharges:
  """Surcharges computed before sending the reminder, passed to the email template and persisted on the
  invoice_reminders row for audit."""

  # Dröjsmålsränta: a share of the invoice total, so it carries the INVOICE currency.
  interest_amount: Any
  interest_rate: Any
  interest_from_date: str | None
  interest_days: int
  # Lagstadgad påminnelseavgift, always in SEK (Lag 1981:739; booked 1510/3990 in SEK). Deliberately NOT summed with
  # the invoice-currency amounts: the template derives the per-currency amount to pay.
  reminder_fee: Any


def now_utc() -> datetime:
  """The run's instant (`new Date()`); tests pin it."""
  return datetime.now(UTC)


def determine_reminder_level(days_overdue: int, existing_levels: Sequence[int], config: ReminderDaysConfig | None = None) -> ReminderLevel | None:
  """The reminder level to send for `days_overdue`, or None. The highest eligible level is checked first, preserving
  the behavior when a previous cron run was missed."""
  config = config if config is not None else get_reminder_days_config()
  if days_overdue >= config[3] and 3 not in existing_levels:
    return 3
  if days_overdue >= config[2] and 2 not in existing_levels:
    return 2
  if days_overdue >= config[1] and 1 not in existing_levels:
    return 1
  return None


def calculate_days_overdue(due_date: str) -> int:
  """Whole days from the due date (UTC midnight, `new Date('YYYY-MM-DD')`) to now, floored."""
  due = datetime.fromisoformat(f"{due_date}T00:00:00+00:00")
  return math.floor((now_utc() - due).total_seconds() * 1000 / (1000 * 60 * 60 * 24))


def _has_payment_account(invoice: Row, company: Row) -> bool:
  currency = invoice.get("currency")
  return has_usable_invoice_payment_account(resolve_invoice_payment_account(company, currency, invoice.get("payment_details")), currency)


async def send_reminder(
  invoice: Row,
  company: Row,
  reminder_level: ReminderLevel,
  action_token: str,
  surcharges: ReminderSurcharges,
  sender: invoice_sender.InvoiceSenderIdentity | None = None,
) -> dict[str, Any]:
  """Mail one reminder; {success, error?}. `invoice` carries its `customer`."""
  customer = invoice["customer"]
  if not customer.get("email"):
    return {"success": False, "error": "Customer has no email"}

  # Backstop for direct callers: process_overdue_reminders applies this same gate BEFORE booking the fee and inserting
  # the reminder row. A reminder with no payment account for the invoice currency would print nothing to pay to, or
  # (before this gate) the SEK account's IBAN on a EUR invoice.
  currency = invoice.get("currency")
  if not _has_payment_account(invoice, company):
    _log.warning(
      "Skipping reminder: no payment account configured for invoice currency",
      invoiceId=str(invoice.get("id")),
      invoiceNumber=invoice.get("invoice_number"),
      currency=currency,
    )
    return {"success": False, "error": f"INVOICE_PAYMENT_ACCOUNT_MISSING:{currency}"}

  days_overdue = calculate_days_overdue(invoice["due_date"])

  # Brand mail (WL-13): the action link points at the company's home domain and the mail rides the brand's verified
  # sender domain, while the COMPANY stays the displayed sender. No brand = canonical URL and the default From header.
  brand = await brand_sender.get_sender_for_company(invoice["company_id"])
  base_url = brand_sender.get_base_url_for_brand(brand.brand)
  action_url = f"{base_url}/invoice-action/{action_token}"

  # Cron send: no user to fall back to for Reply-To.
  reply_to = resolve_invoice_reply_to(company)
  email_data = ReminderEmailData(
    invoice=invoice,
    customer=customer,
    company=company,
    reminder_level=reminder_level,
    days_overdue=days_overdue,
    action_url=action_url,
    interest_amount=surcharges.interest_amount,
    interest_rate=surcharges.interest_rate,
    interest_from_date=surcharges.interest_from_date or "",
    interest_days=surcharges.interest_days,
    reminder_fee=surcharges.reminder_fee,
    reply_to=reply_to,
  )

  result = await get_email_service().send_email(
    SendEmailOptions(
      to=customer["email"],
      subject=generate_reminder_email_subject(email_data),
      html=generate_reminder_email_html(email_data),
      text=generate_reminder_email_text(email_data),
      reply_to=reply_to,
      from_name=company.get("company_name") or None,
      from_address=brand.from_address or None,
      # The company's own verified sender wins over the brand address.
      from_=sender,
    )
  )
  return {"success": result.success, "error": result.error}


def _cron_context(company_id: Any) -> DBContext:
  return DBContext(company_id=UUID(str(company_id)), actor_type="cron")


@asynccontextmanager
async def _company_session(company_id: Any) -> AsyncIterator[AsyncSession]:
  async with AsyncSessionMaker() as session:
    await set_session_context(session, _cron_context(company_id))
    yield session


async def _commit(session: AsyncSession, company_id: Any) -> None:
  """Commit, then scope the next transaction to the company again (the context is transaction-local)."""
  await session.commit()
  await set_session_context(session, _cron_context(company_id))


# Positive allowlist: inherently excludes 'paid', 'partially_paid', 'cancelled', 'credited'. Including 'overdue' ensures
# level-2 / level-3 reminders re-fire after the first reminder flips status to 'overdue'. Only fakturor are payment
# requests: a sent proforma or quote past its date is not overdue and must never receive a betalningspåminnelse or be
# flipped to 'overdue'. Credit notes (credited_invoice_id set, negative totals) never trigger a payment reminder.
_OVERDUE_INVOICES = """
  SELECT i.*,
         (SELECT to_jsonb(c) FROM customers c WHERE c.id = i.customer_id) AS customer,
         COALESCE((SELECT json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete))
                     FROM invoices cn WHERE cn.credited_invoice_id = i.id), '[]'::json) AS credit_notes
    FROM invoices i
   WHERE i.status = ANY(CAST(:statuses AS text[]))
     AND i.document_type = 'invoice'
     AND i.credited_invoice_id IS NULL
     AND i.due_date <= CAST(CAST(:cutoff AS text) AS date)
   ORDER BY i.due_date ASC
"""

_CURRENT_INVOICE = """
  SELECT i.status,
         COALESCE((SELECT json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete))
                     FROM invoices cn WHERE cn.credited_invoice_id = i.id), '[]'::json) AS credit_notes
    FROM invoices i
   WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)
"""


def _active_credit_notes(credit_notes: Sequence[Row] | None) -> list[Row]:
  return [cn for cn in credit_notes or [] if cn.get("status") != "cancelled" and cn.get("creation_complete") is not False]


async def process_overdue_reminders() -> ProcessRemindersResult:
  """Process all overdue invoices and send reminders; the main function of the reminder job."""
  results: list[ReminderResult] = []
  now = now_utc()

  # Company schedules can start as early as one day overdue. Fetch that bounded candidate set, then apply each
  # company's thresholds below.
  cutoff = (now - timedelta(days=1)).date().isoformat()
  try:
    async with AsyncSessionMaker() as session:
      overdue_invoices = [
        pg_row(row) for row in (await session.execute(text(_OVERDUE_INVOICES), {"statuses": list(_ACTIVE_STATUSES), "cutoff": cutoff})).mappings().all()
      ]
  except Exception as e:
    _log.error("Error fetching overdue invoices:", error=repr(e))
    return {"processed": 0, "sent": 0, "failed": 0, "results": []}

  if not overdue_invoices:
    _log.info("No overdue invoices found")
    return {"processed": 0, "sent": 0, "failed": 0, "results": []}

  _log.info(f"Found {len(overdue_invoices)} overdue invoices to process")

  for invoice in overdue_invoices:
    async with _company_session(invoice["company_id"]) as session:
      result = await _process_invoice(session, invoice)
    if result is not None:
      results.append(result)

  sent = sum(1 for r in results if r["success"])
  return {"processed": len(results), "sent": sent, "failed": len(results) - sent, "results": results}


def _result(invoice: Row, customer: Row, level: ReminderLevel, success: bool, error: str | None = None) -> ReminderResult:
  return {
    "invoiceId": invoice["id"],
    "invoiceNumber": invoice["invoice_number"],
    "customerEmail": customer["email"],
    "reminderLevel": level,
    "success": success,
    "error": error,
  }


async def _process_invoice(session: AsyncSession, invoice: dict[str, Any]) -> ReminderResult | None:
  number = invoice["invoice_number"]
  if _active_credit_notes(invoice.get("credit_notes")):
    _log.info(f"Skipping invoice {number}: active credit note exists")
    return None

  customer = invoice.get("customer")
  if not customer or not customer.get("email"):
    _log.info(f"Skipping invoice {number}: customer has no email")
    return None

  existing = (
    await session.execute(text("SELECT reminder_level, response_type FROM invoice_reminders WHERE invoice_id = CAST(:i AS uuid)"), {"i": invoice["id"]})
  ).all()

  # Skip if customer already responded (marked paid OR disputed): they've told us they don't want another reminder.
  # The business owner still needs to record the actual payment to flip status and post the journal entry; we don't do
  # that here because the customer action is unauthenticated and posting a JE without a verified payment would put the
  # books out of sync.
  if any(r.response_type is not None for r in existing):
    _log.info(f"Skipping invoice {number}: customer already responded via reminder link")
    return None

  existing_levels = [r.reminder_level for r in existing]
  days_overdue = calculate_days_overdue(invoice["due_date"])

  company_row = (
    (await session.execute(text("SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": invoice["company_id"]})).mappings().first()
  )
  if company_row is None:
    _log.error(f"Skipping invoice {number}: company settings not found")
    fallback_level = determine_reminder_level(days_overdue, existing_levels)
    return _result(invoice, customer, fallback_level, False, "Company settings not found") if fallback_level else None
  company = pg_row(company_row)

  # Per-company kill switch (settings -> Fakturering -> "Skicka automatiska påminnelser").
  if company.get("send_invoice_reminders") is False:
    _log.info(f"Skipping invoice {number}: automatic reminders disabled for company {invoice['company_id']}")
    return None

  reminder_level = determine_reminder_level(days_overdue, existing_levels, get_reminder_days_config(company))
  if not reminder_level:
    _log.info(
      f"Skipping invoice {number}: no reminder needed ({days_overdue} days overdue, existing levels: {', '.join(str(level) for level in existing_levels)})"
    )
    return None

  # Payment-account gate, BEFORE any write: the fee journal entry and the invoice_reminders row must not exist for a
  # reminder that never goes out (that would book a 60 kr fee and burn the level for an email the customer never got).
  # The level stays open and fires next run.
  if not _has_payment_account(invoice, company):
    _log.warning(
      "Skipping reminder: no payment account configured for invoice currency", invoiceId=invoice["id"], invoiceNumber=number, currency=invoice["currency"]
    )
    return _result(invoice, customer, reminder_level, False, f"INVOICE_PAYMENT_ACCOUNT_MISSING:{invoice['currency']}")

  # Race-window guard: re-check invoice status immediately before sending. A payment match arriving during the run
  # shouldn't produce a reminder for an already-paid invoice.
  current = (await session.execute(text(_CURRENT_INVOICE), {"id": invoice["id"], "c": invoice["company_id"]})).mappings().first()
  if current is None or current["status"] not in _ACTIVE_STATUSES or _active_credit_notes(current["credit_notes"]):
    _log.info(f"Skipping invoice {number}: status changed to {current['status'] if current is not None else 'unknown'} mid-run")
    return None

  # Statutory late-payment interest (Räntelagen §6): the company override if set, else Riksbankens referensränta + 8
  # pp. Interest accrues on what the customer actually owes: the invoice's "Att betala" (öre-rounded total minus any
  # ROT/RUT-avdrag), never on the Skatteverket share sitting on 1513.
  as_of_date = now_utc().date().isoformat()
  interest = calculate_late_payment_interest(
    reminder_principal(invoice, company), invoice["due_date"], as_of_date, company.get("reminder_interest_rate_override")
  )

  # The lagstadgad påminnelseavgift (Lag 1981:739, max 60 kr), clamped at 60 kr even if company_settings somehow holds
  # a higher value (defense in depth against a stale DB row).
  fee_amount = company.get("reminder_fee_amount")
  reminder_fee = min(Decimal(60), js_round2(60 if fee_amount is None else fee_amount)) if company.get("reminder_fee_enabled") else Decimal(0)

  # Book the fee BEFORE creating the invoice_reminders row (to persist fee_journal_entry_id) and before the email, so
  # the fee is charged ONLY when its verifikat exists: a fee in the email (and on the action page, which reads the
  # row) with no booking is a claim the ledger does not know about. A failed booking (engine error) or a skipped one
  # (no open fiscal period) is logged and the reminder still goes out, without the fee. The fee carries the reminded
  # invoice's dimensions.
  fee_journal_entry_id: str | None = None
  if reminder_fee > 0:
    try:
      async with session.begin_nested():
        fee_result = await reminder_fee_entries.create_reminder_fee_entry(
          session,
          {
            "invoiceId": invoice["id"],
            "invoiceNumber": number,
            "companyId": invoice["company_id"],
            "userId": invoice["user_id"],
            "feeAmount": reminder_fee,
            "asOfDate": as_of_date,
            "invoiceDefaultDimensions": invoice.get("default_dimensions"),
          },
        )
      fee_journal_entry_id = str(fee_result["journal_entry_id"]) if fee_result and fee_result.get("journal_entry_id") else None
    except Exception as fee_error:
      _log.error(f"Failed to book reminder fee for invoice {number}:", error=repr(fee_error))
    if not fee_journal_entry_id:
      _log.warning("Sending reminder without its fee: the fee was not booked", invoiceId=invoice["id"], invoiceNumber=number)
  charged_fee = reminder_fee if fee_journal_entry_id else Decimal(0)

  # No "totalDue" scalar on purpose: invoice.total and the interest are in the invoice currency while the fee is a
  # statutory SEK amount. The email template splits the amount to pay per currency.

  # Create the reminder record first (to get the action token), persisting the computed surcharges so the public action
  # page and the audit trail show them.
  try:
    async with session.begin_nested():
      reminder_id, action_token = (
        await session.execute(
          text("""
            INSERT INTO invoice_reminders (invoice_id, user_id, company_id, reminder_level, email_to, interest_amount, interest_rate,
                                           interest_from_date, interest_days, reminder_fee, fee_journal_entry_id)
            VALUES (CAST(:i AS uuid), CAST(:u AS uuid), CAST(:c AS uuid), :level, :email, :ia, :ir, CAST(CAST(:ifd AS text) AS date), :idays, :fee,
                    CAST(:fje AS uuid))
            RETURNING id, action_token
          """),
          {
            "i": invoice["id"],
            "u": invoice["user_id"],
            "c": invoice["company_id"],
            "level": reminder_level,
            "email": customer["email"],
            "ia": interest.amount,
            "ir": interest.rate,
            "ifd": interest.from_date,
            "idays": interest.days,
            "fee": charged_fee,
            "fje": fee_journal_entry_id,
          },
        )
      ).one()
  except Exception as reminder_error:
    _log.error(f"Failed to create reminder record for invoice {number}:", error=repr(reminder_error))
    await _commit(session, invoice["company_id"])
    return _result(invoice, customer, reminder_level, False, "Failed to create reminder record")

  await _commit(session, invoice["company_id"])

  send_result = await send_reminder(
    {**invoice, "customer": customer},
    company,
    reminder_level,
    action_token,
    ReminderSurcharges(
      interest_amount=interest.amount,
      interest_rate=interest.rate,
      interest_from_date=interest.from_date,
      interest_days=interest.days,
      reminder_fee=charged_fee,
    ),
    await invoice_sender.resolve_invoice_sender(session, invoice["company_id"], company.get("company_name")),
  )

  if send_result["success"]:
    _log.info(f"Sent level {reminder_level} reminder for invoice {number} to {customer['email']}")
    # The answer page opens only the link of a reminder that went out (reminder_answer).
    await session.execute(text("UPDATE invoice_reminders SET status = 'sent', sent_at = now() WHERE id = :id"), {"id": reminder_id})
    await _commit(session, invoice["company_id"])
    if invoice["status"] == "sent":
      await session.execute(text("UPDATE invoices SET status = 'overdue' WHERE id = CAST(:i AS uuid)"), {"i": invoice["id"]})
      await _commit(session, invoice["company_id"])
  else:
    _log.error(f"Failed to send reminder for invoice {number}:", error=send_result.get("error"))

  return _result(invoice, customer, reminder_level, send_result["success"], send_result.get("error"))
