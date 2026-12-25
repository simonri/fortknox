"""Payment history for reconstructing a reskontra as of an arbitrary date (port of src/lib/reports/reskontra-payments.ts)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore

_ZERO = Decimal(0)

PaymentTable = Literal["invoice_payments", "supplier_invoice_payments"]
_INVOICE_ID_COLUMN = {"invoice_payments": "invoice_id", "supplier_invoice_payments": "supplier_invoice_id"}
# A customer draft or cancelled credit note never credited anything; a supplier one storno'd by uncredit rests at
# 'reversed' with its original restored.
_NO_EFFECT = {"invoices": ["draft", "cancelled"], "supplier_invoices": ["reversed"]}


@dataclass(frozen=True, slots=True)
class PaymentsAsOf:
  """`paid_through` sums each invoice's payment rows dated on or before the as-of date (invoice currency, a running
  roundOre sum). `has_rows` marks invoices with ANY payment rows, any date: "paid, but later" is reconstructable, "no
  rows recorded at all" is not. `credited_after`: invoices a kreditfaktura dated after the as-of date credited
  (fetch_credited_after), only when the caller added it."""

  paid_through: dict[str, Decimal]
  has_rows: set[str]
  credited_after: frozenset[str] | None = None


def _amount(value: Any) -> Decimal:
  return _ZERO if value is None else Decimal(str(value))


async def fetch_payments_as_of(session: AsyncSession, table: str, invoice_id_column: str, company_id: UUID | str, as_of_date: str) -> PaymentsAsOf:
  """fetchPaymentsAsOf: the company's payment rows of one invoice ledger, per invoice, as of `as_of_date` (inclusive)."""
  if _INVOICE_ID_COLUMN.get(table) != invoice_id_column:
    raise ValueError(f"{table}.{invoice_id_column} is no payment table's invoice column")
  rows = await session.execute(
    text(f"SELECT {invoice_id_column} AS invoice_id, amount, payment_date FROM {table} WHERE company_id = CAST(:c AS uuid) ORDER BY id"),
    {"c": str(company_id)},
  )
  as_of = date.fromisoformat(as_of_date)
  paid_through: dict[str, Decimal] = {}
  has_rows: set[str] = set()
  for row in rows:
    if row.invoice_id is None:
      continue
    invoice_id = str(row.invoice_id)
    has_rows.add(invoice_id)
    if row.payment_date is not None and row.payment_date <= as_of:
      paid_through[invoice_id] = round_ore(paid_through.get(invoice_id, _ZERO) + _amount(row.amount))
  return PaymentsAsOf(paid_through, has_rows)


def payments_as_of_from_facts(rows: Iterable[Mapping[str, Any]]) -> PaymentsAsOf:
  """paymentsAsOfFromFacts: the same aggregate from the payment facts a ledger's population read attaches to each invoice
  (`has_payment_rows`, and `payment_amounts` of the rows dated on or before the as-of date, in id order)."""
  paid_through: dict[str, Decimal] = {}
  has_rows: set[str] = set()
  for row in rows:
    if not row["has_payment_rows"]:
      continue
    has_rows.add(row["id"])
    amounts = row["payment_amounts"] or []
    if not amounts:
      continue
    paid = _ZERO
    for amount in amounts:
      paid = round_ore(paid + _amount(amount))
    paid_through[row["id"]] = paid
  return PaymentsAsOf(paid_through, has_rows)


async def fetch_credited_after(session: AsyncSession, table: str, company_id: UUID | str, as_of_date: str) -> set[str]:
  """fetchCreditedAfter: the invoices of one ledger that a kreditfaktura dated AFTER `as_of_date` credited. A credit
  settles its original on its own date, so on the as-of date those invoices were still open. Only a credit note that took
  effect counts."""
  excluded = _NO_EFFECT[table]
  rows = await session.execute(
    text(f"""
      SELECT DISTINCT credited_invoice_id FROM {table}
      WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id IS NOT NULL AND invoice_date > :d AND status <> ALL(CAST(:excluded AS text[]))
    """),
    {"c": str(company_id), "d": date.fromisoformat(as_of_date), "excluded": excluded},
  )
  return {str(row.credited_invoice_id) for row in rows}


def resolve_outstanding_as_of(invoice: Mapping[str, Any], total: Any, live_outstanding: Any, payments: PaymentsAsOf, as_of_date: str) -> dict[str, Any]:
  """resolveOutstandingAsOf: {outstanding (invoice currency), basis}, the first rule that applies.

  1. 'payment_rows': they are authoritative. The total minus the rows dated on or before the date, including "all
     payments came later", which reopens the full total.
  2. 'paid_at': paid by the date, the live outstanding stands; paid after it, the full total was open.
  3. 'credit_note': a later kreditfaktura credited it (only when the caller supplied `credited_after`), so the full total
     was open.
  4. 'assumed': nothing dates the settlement, so the live state is assumed to have stood; a caller that acts on the
     figure (the kontantmetod cut-off) must say so."""
  if invoice["id"] in payments.has_rows:
    return {"outstanding": round_ore(_amount(total) - payments.paid_through.get(invoice["id"], _ZERO)), "basis": "payment_rows"}
  if invoice.get("paid_at"):
    return {"outstanding": live_outstanding if str(invoice["paid_at"])[:10] <= as_of_date else total, "basis": "paid_at"}
  if payments.credited_after is not None and invoice["id"] in payments.credited_after:
    return {"outstanding": total, "basis": "credit_note"}
  return {"outstanding": live_outstanding, "basis": "assumed"}


def outstanding_as_of(invoice: Mapping[str, Any], total: Any, live_outstanding: Any, payments: PaymentsAsOf, as_of_date: str) -> Any:
  """outstandingAsOf: the outstanding alone, for callers that do not need the basis."""
  return resolve_outstanding_as_of(invoice, total, live_outstanding, payments, as_of_date)["outstanding"]
