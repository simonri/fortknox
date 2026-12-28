"""Port of src/lib/collections/readiness.ts (early, for invoicing.api.16): everything a handover of one invoice is decided on,
loaded once: the invoice and its customer, the company's rounding, the open case, credit notes, the delivery history, the
customer's answers to our reminders, whether the invoice came from another system, and the bank check. The dialog's GET and the
commit both read it, so the commit re-checks exactly what the dialog showed.

Every read filters on the company: the callers have already established that the actor is a non-viewer member of it.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.invoices.collections_bank_check import run_bank_check
from api.invoices.collections_case import load_open_case_for_invoice
from api.invoices.collections_eligibility import Eligibility, evaluate_eligibility
from api.invoices.collections_personal_number import DebtorPersonalNumber, normalize_debtor_personal_number
from api.invoices.collections_rows import Row, failure_text, read_row, read_rows
from api.logging import Logger

_default_log = structlog.get_logger("collections/readiness")

type DeliveryEvidence = Literal["delivered", "not_delivered", "no_history"]

HANDOVER_INVOICE_COLUMNS = """id, company_id, customer_id, status, document_type, credited_invoice_id, is_self_billed, currency, invoice_number,
  invoice_date, due_date, total, vat_amount, paid_amount, paid_at, remaining_amount, deduction_total, deduction_reclaimed_total, ore_rounding,
  payment_cash_account_id, your_reference"""
HANDOVER_CUSTOMER_COLUMNS = """id, name, customer_type, country, address_line1, address_line2, postal_code, city, org_number, vat_number, customer_number,
  email, phone, collections_excluded"""


class HandoverContext(TypedDict):
  invoice: Row
  # The customer's columns with `personalNumber`.
  customer: Row | None
  openCase: Row | None
  eligibility: Eligibility
  bankCheck: dict[str, Any]
  # invoice_payments rows on the invoice: the payments the provider is told about.
  payments: list[Row]
  today: str


class HandoverNotFoundError(Exception):
  def __init__(self, message: str = "Invoice not found") -> None:
    super().__init__(message)


def is_closed_paid(row: Mapping[str, Any] | None) -> bool:
  """A case the provider closed as paid (the latest registered one decides)."""
  return row is not None and not row["is_open"] and row["stage"] == "closed_paid"


def reminder_response_of(responses: Iterable[str]) -> Literal["disputed", "marked_paid"] | None:
  """The customer's answer to our reminders that a person must have handled."""
  given = set(responses)
  return "disputed" if "disputed" in given else "marked_paid" if "marked_paid" in given else None


async def load_handover_invoice(session: AsyncSession, company_id: Any, invoice_id: str) -> tuple[Row, Row | None]:
  """The invoice and its customer's row (with the stored personal_number, still encrypted). Raises HandoverNotFoundError."""
  invoice = await read_row(
    session,
    f"SELECT {HANDOVER_INVOICE_COLUMNS} FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=str(company_id),
    i=invoice_id,
  )
  if invoice is None:
    raise HandoverNotFoundError
  customer_row = await read_row(
    session,
    f"SELECT {HANDOVER_CUSTOMER_COLUMNS}, personal_number FROM customers WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=str(company_id),
    i=invoice["customer_id"],
  )
  return invoice, customer_row


def reveal_debtor_personal_number(
  stored: str | None,
  *,
  now: datetime,
  today: str,
  purpose: Literal["collections_check", "collections_handover"],
  customer_id: str,
  user_id: str | None,
  log: Logger | None = None,
) -> DebtorPersonalNumber:
  """The customer's personnummer as the provider would get it. Decrypting is a reveal: who did it, for which customer and why is
  logged, never the value."""
  if not stored:
    return {"status": "none"}
  log = log or _default_log
  try:
    plaintext = reveal_stored_customer_personal_number(stored)
  except Exception as error:
    log.error("customer personal_number unreadable for collections", customerId=customer_id, reason=failure_text(error))  # noqa: TRY400 (no traceback: it could carry the value)
    return {"status": "invalid"}
  log.info("customer personal number revealed", purpose=purpose, customerId=customer_id, userId=user_id)
  return normalize_debtor_personal_number(plaintext, now, today)


def to_handover_customer(row: Mapping[str, Any] | None, personal_number: DebtorPersonalNumber) -> Row | None:
  if row is None:
    return None
  return {**{k: v for k, v in row.items() if k != "personal_number"}, "personalNumber": personal_number}


_UNDELIVERED = frozenset({"bounced", "suppressed", "failed"})
_PEPPOL_TAKEN = frozenset({"transport_succeeded", "recipient_acknowledged", "business_accepted"})


def delivery_evidence(email_deliveries: Sequence[Mapping[str, Any]], peppol_deliveries: Sequence[Mapping[str, Any]]) -> DeliveryEvidence:
  """What reached the customer: delivered, attempted without proof, or no history at all."""
  if any(d["status"] == "marked_sent" or (d["status"] == "sent" and d["provider_status"] not in _UNDELIVERED) for d in email_deliveries) or any(
    d["status"] in _PEPPOL_TAKEN for d in peppol_deliveries
  ):
    return "delivered"
  return "not_delivered" if email_deliveries or peppol_deliveries else "no_history"


class InvoiceDeliveryFacts(TypedDict):
  # Credit notes against the invoice that are not cancelled.
  creditNotes: list[Row]
  delivery: DeliveryEvidence
  # The invoice came from another system (a provider migration).
  imported: bool


async def load_invoice_delivery_facts(session: AsyncSession, company_id: Any, invoice_id: str) -> InvoiceDeliveryFacts:
  """Read once for the collections handover and for the reminder sender, so both judge "credited", "delivered" and "imported" by
  the same rows."""
  where = "company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid)"
  key = {"c": str(company_id), "i": invoice_id}
  credit_notes = await read_rows(
    session, "SELECT status FROM invoices WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:i AS uuid) AND status <> 'cancelled'", **key
  )
  emails = await read_rows(session, f"SELECT status, provider_status FROM invoice_deliveries WHERE {where}", **key)
  peppol = await read_rows(session, f"SELECT status FROM peppol_deliveries WHERE {where}", **key)
  imported = await read_row(
    session,
    """SELECT id FROM migration_source_records
       WHERE company_id = CAST(:c AS uuid) AND resource = 'salesInvoices' AND target_id = CAST(:i AS uuid) LIMIT 1""",
    **key,
  )
  return {"creditNotes": credit_notes, "delivery": delivery_evidence(emails, peppol), "imported": imported is not None}


async def load_company_ore_rounding(session: AsyncSession, company_id: Any) -> bool | None:
  settings = await read_row(session, "SELECT ore_rounding FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=str(company_id))
  return settings["ore_rounding"] if settings else None


async def load_handover_context(
  session: AsyncSession,
  company_id: Any,
  invoice_id: str,
  *,
  connection: Mapping[str, Any],
  features: Mapping[str, Any] | None,
  purpose: Literal["collections_check", "collections_handover"],
  user_id: str | None,
  dismissed_transaction_ids: Collection[str] = (),
  now: datetime | None = None,
  log: Logger | None = None,
) -> HandoverContext:
  now = now or datetime.now(UTC)
  today = today_iso_stockholm(now)
  invoice, customer_row = await load_handover_invoice(session, company_id, invoice_id)
  key = {"c": str(company_id), "i": invoice_id}
  ore_rounding = await load_company_ore_rounding(session, company_id)
  open_case = await load_open_case_for_invoice(session, company_id, invoice_id)
  latest_case = await read_row(
    session,
    """SELECT stage, is_open FROM collection_cases
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND submission_status = 'registered' ORDER BY created_at DESC LIMIT 1""",
    **key,
  )
  facts = await load_invoice_delivery_facts(session, company_id, invoice_id)
  reminders = await read_rows(
    session,
    "SELECT response_type FROM invoice_reminders WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND response_type IS NOT NULL",
    **key,
  )
  payments = await read_rows(
    session, "SELECT id, payment_date, amount FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid)", **key
  )

  personal_number: DebtorPersonalNumber = {"status": "none"}
  if customer_row is not None and customer_row["customer_type"] == "individual":
    personal_number = reveal_debtor_personal_number(
      customer_row["personal_number"], now=now, today=today, purpose=purpose, customer_id=customer_row["id"], user_id=user_id, log=log
    )
  customer = to_handover_customer(customer_row, personal_number)

  eligibility = evaluate_eligibility(
    {
      "invoice": invoice,
      "customer": customer,
      "today": today,
      "companyOreRounding": ore_rounding,
      "connection": connection,
      "features": features,
      "openCase": open_case,
      "latestCaseClosedPaid": is_closed_paid(latest_case),
      "creditNotes": facts["creditNotes"],
      "delivery": facts["delivery"],
      "imported": facts["imported"],
      "reminderResponse": reminder_response_of(r["response_type"] for r in reminders),
    }
  )
  bank_check = await run_bank_check(
    session,
    company_id,
    invoice=invoice,
    customer_name=customer["name"] if customer else None,
    remaining=eligibility["claim"]["remaining"],
    dismissed_transaction_ids=dismissed_transaction_ids,
    today=today,
    now=now,
  )
  return {
    "invoice": invoice,
    "customer": customer,
    "openCase": open_case,
    "eligibility": eligibility,
    "bankCheck": bank_check,
    "payments": payments,
    "today": today,
  }
