"""The customer's answer to a reminder (src/lib/reminders/answer.ts and answer-limits.ts, invoicing.api.27; ported early
by invoicing.delta.02): the public page behind the link in every reminder mail (/invoice-action/$token). The token is
the only key, so this reads whatever company the reminder belongs to and returns only what the page shows.

The page shows what is left to pay today, not the printed total, in the customer's language. "Jag har betalat" and
"Något stämmer inte" both stop further reminders of the invoice, and the customer may say why in a short note the
company sees on the invoice. An invoice the company credited, cancelled or wrote off is closed: nothing is left to pay
on it, whatever remaining_amount still says (crediting changes the status, not the amount).

Reminders of the old sender may carry a fee and interest; they are shown as they were sent. New reminders carry
neither.

TS's retry without the note, for a deploy ahead of the migration that added response_note, has no counterpart: the
column exists in every Fortknox database.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_eligibility import collection_claim
from api.invoices.rows import select_one
from api.mailer.reminder_templates import REMINDER_FEE_CURRENCY, calculate_reminder_amounts
from api.money import round_ore, to_double

REMINDER_ANSWER_ACTIONS = ("marked_paid", "disputed")
REMINDER_ANSWER_NOTE_MAX = 1000

# Invoice statuses that leave nothing to pay without the invoice being paid.
_CLOSED_INVOICE_STATUSES = ("credited", "cancelled", "written_off")

type RecordAnswerResult = Literal["recorded", "not_found", "already_answered"]


@dataclass(frozen=True, slots=True)
class ReminderAnswer:
  # The reminder's company, for the page's brand.
  company_id: str
  # ReminderAnswerView, keyed as the page reads it.
  view: dict[str, Any]


async def _find_sent_reminder(session: AsyncSession, token: str) -> dict[str, Any] | None:
  """A reminder that reached the customer, by its link token; None for any other token. Sent, or reserved or failed
  after the provider took the mail (it gave a message id): such a mail most likely reached the customer, and the link in
  it must still open."""
  return await select_one(
    session,
    """
      SELECT r.id, r.company_id, r.reminder_level, r.response_type, r.action_token_used, r.interest_amount, r.interest_rate,
             r.interest_days, r.reminder_fee,
             (SELECT jsonb_build_object(
                'status', i.status, 'invoice_number', i.invoice_number, 'invoice_date', i.invoice_date, 'due_date', i.due_date,
                'total', i.total, 'vat_amount', i.vat_amount, 'currency', i.currency, 'paid_amount', i.paid_amount,
                'deduction_total', i.deduction_total, 'remaining_amount', i.remaining_amount,
                'credited_invoice_id', i.credited_invoice_id, 'ore_rounding', i.ore_rounding,
                'customer', (SELECT jsonb_build_object('name', cu.name, 'language', cu.language) FROM customers cu WHERE cu.id = i.customer_id))
                FROM invoices i WHERE i.id = r.invoice_id) AS invoice
        FROM invoice_reminders r
       WHERE r.action_token = :t
         AND (r.status = 'sent' OR (r.status IN ('reserved', 'failed') AND r.provider_message_id IS NOT NULL))
    """,
    {"t": token},
  )


async def load_reminder_answer(session: AsyncSession, token: str) -> ReminderAnswer | None:
  """loadReminderAnswer: the page's view of a sent reminder, and its company for the brand; None for any other token."""
  reminder = await _find_sent_reminder(session, token)
  invoice = reminder.get("invoice") if reminder else None
  if not reminder or not invoice:
    return None

  company = (
    await select_one(
      session,
      "SELECT company_name, ore_rounding FROM company_settings WHERE company_id = CAST(:c AS uuid)",
      {"c": str(reminder["company_id"])},
    )
    or {}
  )

  claim = collection_claim(invoice, company.get("ore_rounding"))
  owed = 0.0 if to_double(invoice.get("remaining_amount") or 0) <= 0 else to_double(claim.remaining)
  closed_as = invoice["status"] if invoice["status"] in _CLOSED_INVOICE_STATUSES else None
  remaining = 0.0 if closed_as else owed
  interest_amount = to_double(reminder.get("interest_amount") or 0)
  reminder_fee = to_double(reminder.get("reminder_fee") or 0)
  # A closed invoice owes nothing, the old sender's fee and interest included.
  total_due, fee_due_separately = 0.0, 0.0
  if not closed_as:
    amounts = calculate_reminder_amounts(invoice_total=remaining, interest_amount=interest_amount, reminder_fee=reminder_fee, currency=invoice["currency"])
    total_due, fee_due_separately = to_double(amounts.total_due), to_double(amounts.fee_due_separately)
  customer = invoice.get("customer") or {}

  return ReminderAnswer(
    company_id=str(reminder["company_id"]),
    view={
      "language": "en" if customer.get("language") == "en" else "sv",
      "companyName": (company.get("company_name") or "").strip(),
      "customerName": customer.get("name"),
      "invoiceNumber": invoice.get("invoice_number"),
      "invoiceDate": invoice["invoice_date"],
      "dueDate": invoice["due_date"],
      "currency": invoice["currency"],
      # What the invoice asked for, what came in against it and what is left to pay today, in `currency`.
      "amount": to_double(claim.amount),
      "paid": max(0.0, to_double(round_ore(to_double(claim.amount) - owed))),
      "remaining": remaining,
      # The invoice is closed without being paid; None while it is open or paid.
      "closedAs": closed_as,
      "reminderLevel": reminder["reminder_level"],
      "alreadyResponded": bool(reminder.get("action_token_used")),
      "previousResponse": reminder.get("response_type"),
      "interestAmount": interest_amount,
      "interestRate": to_double(reminder.get("interest_rate") or 0),
      "interestDays": reminder.get("interest_days"),
      # The old sender's påminnelseavgift, always SEK (Lag 1981:739); apart from the total on a foreign invoice.
      "reminderFee": reminder_fee,
      "reminderFeeCurrency": REMINDER_FEE_CURRENCY,
      "totalDue": total_due,
      "feeDueSeparately": fee_due_separately,
    },
  )


async def record_reminder_answer(session: AsyncSession, *, token: str, action: str, note: str | None, now: datetime) -> RecordAnswerResult:
  """recordReminderAnswer: records the customer's answer once; a used link answers already_answered."""
  reminder = await _find_sent_reminder(session, token)
  if reminder is None:
    return "not_found"
  if reminder.get("action_token_used"):
    return "already_answered"

  # Only an unused link is written: two answers racing, the second finds it used.
  answer_note = ", response_note = :note" if note else ""
  written = (
    await session.execute(
      text(f"""
        UPDATE invoice_reminders SET response_type = :action, response_at = :now, action_token_used = true{answer_note}
         WHERE id = CAST(:id AS uuid) AND action_token_used = false
        RETURNING id
      """),
      {"action": action, "now": now, "id": str(reminder["id"]), **({"note": note} if note else {})},
    )
  ).all()
  return "recorded" if written else "already_answered"
