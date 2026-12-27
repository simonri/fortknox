"""src/lib/invoices/late-payment-interest-report.ts with late-interest-chargeable.ts (ported early by invoicing.api.15):
dröjsmålsränta per customer invoice (accounted#38), what each invoice that was paid late earned in interest, and what each
overdue unpaid invoice has accrued so far. Read only; it books and sends nothing.

Paid late counts only payments recorded here: an invoice_payments row whose verifikat was booked here as a payment
(PAYMENT_SOURCE_TYPES). Imported history is left out on purpose (Accounted's product call 2026-10-26): a paid date that came
with an import, a payment row linked to an imported verifikat, or a registered partial payment without one says when the old
system recorded the payment, which is not a date anyone should charge interest on. Settlements that move no money
(kreditfaktura, kundförlust) and payments a collections provider collected (it charges its own interest) are left out too.

Each late payment earns interest on its own amount from the due date to its payment date, so a partly late invoice is charged
only for the part that was late. An open invoice accrues on its remaining amount up to the as-of date. Amounts stay in the
invoice's currency.

A räntefaktura (is_late_interest_invoice) is never listed: it charges interest and earns none itself, so no interest is ever
charged on interest. A late-paid invoice names the räntefaktura that already charges its interest (late_interest_invoice_id);
a cancelled one charges nothing.

The report is the TS's JSON shape (dicts), its amounts Decimals.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.rows import pg_value
from api.common.db_error import db_error
from api.invoices.display import invoice_display_number
from api.invoices.late_payment_interest import calculate_late_payment_interest, get_annual_interest_rate, get_consumer_rate_ceiling_at
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.money import round_ore
from api.parties.collation import en_key

# journal_entries.source_type of a verifikat that records a customer payment made here.
PAYMENT_SOURCE_TYPES = frozenset(("invoice_paid", "invoice_cash_payment", "bank_transaction", "manual", "correction", "counterparty_setoff"))

_INVOICE_COLUMNS = """
  i.id, i.invoice_number, i.external_invoice_number, i.due_date, i.currency, i.status, i.document_type, i.credited_invoice_id, i.total,
  i.remaining_amount, i.customer_id, i.late_interest_invoice_id, i.is_late_interest_invoice, c.name AS customer_name, c.customer_type
"""


def is_late_interest_chargeable(row: Mapping[str, Any]) -> bool:
  """isLateInterestChargeable: which late-paid invoice a räntefaktura may charge. Paid in full (an open remainder still earns
  interest, so the amount is not final), not charged by a räntefaktura already, some interest to charge, and a customer to
  send the räntefaktura to."""
  return bool(row["fully_paid"]) and row["interest_invoice"] is None and row["interest"] > 0 and row["customer_id"] is not None


def _is_chargeable_invoice(invoice: Mapping[str, Any]) -> bool:
  return invoice["document_type"] == "invoice" and not is_credit_note_document(invoice) and invoice["is_late_interest_invoice"] is not True


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """The rows with uuids and dates as text; amounts stay Decimals."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError as e:
    raise db_error(e) from e
  return [{k: v if isinstance(v, Decimal) else pg_value(v) for k, v in row.items()} for row in rows]


async def get_late_payment_interest_report(session: AsyncSession, company_id: UUID | str, as_of: str) -> dict[str, Any]:
  """getLatePaymentInterestReport: { as_of, rate, rate_is_override, consumer_rate_ceiling, paid_late, overdue_open, totals }.
  consumer_rate_ceiling is the ceiling for private persons on as_of (konsumentkreditlagen 4 kap. 4 §) when the company's own
  rate is above it and their rows are therefore computed at the lower rate, else None."""
  params: dict[str, Any] = {"c": str(company_id), "as_of": as_of}
  settings = await _rows(session, "SELECT reminder_interest_rate_override FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": params["c"]})
  override_rate: Decimal | None = settings[0]["reminder_interest_rate_override"] if settings else None

  payments = await _rows(
    session,
    f"""
      SELECT p.payment_date, p.amount, je.source_type, {_INVOICE_COLUMNS}
        FROM invoice_payments p
        JOIN invoices i ON i.id = p.invoice_id
        LEFT JOIN customers c ON c.id = i.customer_id
        LEFT JOIN journal_entries je ON je.id = p.journal_entry_id
       WHERE p.company_id = CAST(:c AS uuid) AND p.journal_entry_id IS NOT NULL AND p.payment_date <= CAST(CAST(:as_of AS text) AS date)
       ORDER BY p.id
    """,
    params,
  )
  open_invoices = await _rows(
    session,
    f"""
      SELECT {_INVOICE_COLUMNS} FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
       WHERE i.company_id = CAST(:c AS uuid) AND i.document_type = 'invoice' AND i.status = ANY(:owed)
         AND i.due_date < CAST(CAST(:as_of AS text) AS date) AND i.remaining_amount > 0
       ORDER BY i.id
    """,
    {**params, "owed": list(OWED_INVOICE_STATUSES)},
  )
  # The company's räntefakturor: which one charges a late-paid invoice. A cancelled one charges nothing, so its invoices can
  # be charged again.
  late_interest_invoices = await _rows(
    session,
    """
      SELECT id, invoice_number, external_invoice_number, status FROM invoices
       WHERE company_id = CAST(:c AS uuid) AND is_late_interest_invoice AND status <> 'cancelled'
    """,
    {"c": params["c"]},
  )
  charging = {r["id"]: {"id": r["id"], "invoice_number": invoice_display_number(r), "status": r["status"]} for r in late_interest_invoices}

  paid_late: dict[str, dict[str, Any]] = {}
  for payment in payments:
    if not _is_chargeable_invoice(payment) or payment["source_type"] not in PAYMENT_SOURCE_TYPES:
      continue
    amount = payment["amount"]
    if not amount > 0 or payment["payment_date"] <= payment["due_date"]:
      continue
    result = calculate_late_payment_interest(amount, payment["due_date"], payment["payment_date"], override_rate, payment["customer_type"] == "individual")
    row = paid_late.setdefault(
      payment["id"],
      {
        "invoice_id": payment["id"],
        "invoice_number": invoice_display_number(payment),
        "customer_id": payment["customer_id"],
        "customer_name": payment["customer_name"],
        "currency": payment["currency"],
        "due_date": payment["due_date"],
        "paid_late_amount": Decimal(0),
        "last_payment_date": payment["payment_date"],
        "days_late": result.days,
        "interest": Decimal(0),
        "fully_paid": payment["status"] == "paid",
        "interest_invoice": charging.get(payment["late_interest_invoice_id"]),
      },
    )
    row["paid_late_amount"] = round_ore(row["paid_late_amount"] + amount)
    row["interest"] = round_ore(row["interest"] + result.amount)
    if payment["payment_date"] >= row["last_payment_date"]:
      row["last_payment_date"] = payment["payment_date"]
      row["days_late"] = result.days

  overdue_open: list[dict[str, Any]] = []
  for invoice in open_invoices:
    if not _is_chargeable_invoice(invoice):
      continue
    remaining = invoice["remaining_amount"]
    result = calculate_late_payment_interest(remaining, invoice["due_date"], as_of, override_rate, invoice["customer_type"] == "individual")
    overdue_open.append(
      {
        "invoice_id": invoice["id"],
        "invoice_number": invoice_display_number(invoice),
        "customer_name": invoice["customer_name"],
        "currency": invoice["currency"],
        "due_date": invoice["due_date"],
        "remaining_amount": remaining,
        "days_overdue": result.days,
        "interest": result.amount,
      }
    )

  # Newest payment first, then the number; both sorts are stable.
  number_key = await en_key((r["invoice_number"] for r in (*paid_late.values(), *overdue_open)), session)
  paid_late_rows = sorted((r for r in paid_late.values() if r["interest"] > 0), key=lambda r: number_key(r["invoice_number"]))
  paid_late_rows.sort(key=lambda r: r["last_payment_date"], reverse=True)
  overdue_open.sort(key=lambda r: (r["due_date"], number_key(r["invoice_number"])))

  ceiling = get_consumer_rate_ceiling_at(as_of)
  return {
    "as_of": as_of,
    "rate": get_annual_interest_rate(as_of, override_rate),
    "rate_is_override": override_rate is not None,
    "consumer_rate_ceiling": ceiling if override_rate is not None and override_rate > ceiling else None,
    "paid_late": paid_late_rows,
    "overdue_open": overdue_open,
    "totals": _totals_by_currency(paid_late_rows, overdue_open),
  }


def _totals_by_currency(paid_late: list[dict[str, Any]], overdue_open: list[dict[str, Any]]) -> list[dict[str, Any]]:
  totals: dict[str, dict[str, Any]] = {}
  for rows, column in ((paid_late, "paid_late_interest"), (overdue_open, "overdue_interest")):
    for row in rows:
      total = totals.setdefault(row["currency"], {"currency": row["currency"], "paid_late_interest": Decimal(0), "overdue_interest": Decimal(0)})
      total[column] = round_ore(total[column] + row["interest"])
  return [totals[currency] for currency in sorted(totals)]
