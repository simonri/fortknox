"""Everything one reminder decision rests on, read fresh (src/lib/reminders/facts.ts): the invoice and its customer, the
company's settings and whether it may remind anyone at all, the credit notes, what reached the customer, whether the invoice
came from another system, the collections provider's claim on it, and the reminders already on record. The same facts the
collections handover reads, with the same helpers (claim, delivery evidence, reminder guard), so the two never disagree about
what is owed or delivered.

Every read filters on the company: the callers (the daily batch, its commit, the invoice page) have established that the actor
may act for it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.dates import today_iso_stockholm
from api.common.zod import js_trim
from api.invoices.collections_eligibility import collection_claim
from api.invoices.collections_readiness import load_invoice_delivery_facts
from api.invoices.collections_reminder_guard import is_reminder_excluded, load_reminder_exclusions
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.email_recipients import is_email
from api.invoices.reminders_policy import ReminderHistoryEntry, ReminderInvoiceFacts


class ReminderInvoiceNotFoundError(Exception):
  """The invoice is not one of the company's."""

  def __init__(self) -> None:
    super().__init__("Invoice not found")


@dataclass(frozen=True, slots=True)
class ReminderContext:
  # The rows' columns.
  invoice: Row
  customer: Row | None
  company: Row
  # Archived, the archived source of a migration reset, or a sandbox: such a company never reminds anyone, whatever its toggle
  # says (reset sources kept send_invoice_reminders = true).
  company_inactive: bool
  # What the invoice asked for (collection_claim().amount); facts.remaining is what is left of it.
  amount: Decimal
  facts: ReminderInvoiceFacts
  history: list[ReminderHistoryEntry]


def _history_entry(row: Mapping[str, Any]) -> ReminderHistoryEntry:
  sent = row["status"] == "sent" and row["sent_at"]
  return ReminderHistoryEntry(
    level=row["reminder_level"],
    status=row["status"],
    sent_on=today_iso_stockholm(datetime.fromisoformat(row["sent_at"])) if sent else None,
    provider_status=row["provider_status"],
    response_type=row["response_type"],
    legacy=row["mode"] is None,
    # Only a refusal on record frees the level again; anything else may have gone out.
    outcome_unknown=row["outcome_unknown"] is not False if row["status"] == "failed" else None,
  )


async def load_reminder_context(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> ReminderContext:
  """loadReminderContext. Raises ReminderInvoiceNotFoundError."""
  company, invoice_key = str(company_id), str(invoice_id)
  invoice = await read_row(session, "SELECT * FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)", c=company, i=invoice_key)
  if invoice is None:
    raise ReminderInvoiceNotFoundError
  customer = await read_row(
    session, "SELECT * FROM customers WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)", c=company, i=invoice["customer_id"]
  )
  settings = await read_row(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company)
  active = await read_row(
    session,
    """SELECT id FROM companies c WHERE id = CAST(:c AS uuid) AND archived_at IS NULL
         AND NOT EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = c.id)""",
    c=company,
  )
  # Credited, delivered and imported, by the same rows as the collections handover.
  delivery = await load_invoice_delivery_facts(session, company, invoice_key)
  reminders = await read_rows(
    session,
    """SELECT reminder_level, status, sent_at, provider_status, response_type, mode, outcome_unknown FROM invoice_reminders
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) ORDER BY reminder_level""",
    c=company,
    i=invoice_key,
  )
  # Fail closed: the guard raises when it cannot tell.
  guarded = {"id": invoice_key, "company_id": company}
  exclusions = await load_reminder_exclusions(session, [guarded])
  if settings is None:
    raise RuntimeError("company_settings missing")

  # What is owed: the printed amount less what the customer paid, and nothing when the books say nothing remains (the
  # collections rule).
  claim = collection_claim(invoice, settings["ore_rounding"])
  email = js_trim((customer or {}).get("email") or "")
  is_other = is_credit_note_document(invoice) or (invoice["document_type"] or "invoice") != "invoice" or invoice["is_self_billed"]
  facts = ReminderInvoiceFacts(
    kind="other" if is_other else "invoice",
    status=invoice["status"],
    invoice_date=invoice["invoice_date"],
    due_date=invoice["due_date"],
    remaining=claim.remaining if (invoice["remaining_amount"] or 0) > 0 else Decimal(0),
    credited=len(delivery["creditNotes"]) > 0,
    delivery=delivery["delivery"],
    imported=delivery["imported"],
    autogiro=bool(invoice["autogiro_payer_number"]),
    recipient=email if email and is_email(email) else None,
    customer_excluded=customer is not None and customer["reminders_excluded"] is True,
    with_collections=is_reminder_excluded(exclusions, guarded),
  )
  return ReminderContext(
    invoice=invoice,
    customer=customer,
    company=settings,
    company_inactive=active is None or settings["is_sandbox"] is True,
    amount=claim.amount,
    facts=facts,
    history=[_history_entry(row) for row in reminders],
  )
