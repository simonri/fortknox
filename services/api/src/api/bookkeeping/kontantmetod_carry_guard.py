"""The guard on reversing a kontantmetod year-end carry (port of src/lib/bookkeeping/kontantmetod-carry-guard.ts,
bookkeeping.api.14; ported early by bookkeeping.delta.20, whose reverse_entry asks it before any write).

A year_end verifikat that carries an unpaid invoice over the year boundary (kontantmetod_cutoff_entries) is reversed
only on its own date, and not while the carried invoice has a later payment or a posted credit note. A failed read
leaves the decision to the database (the triggers refuse the same cases).
"""

from dataclasses import dataclass
from typing import Any, Literal

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message

log = structlog.get_logger("kontantmetod-carry-guard")


@dataclass(frozen=True, slots=True)
class KontantmetodCarryRef:
  entry_id: str
  kind: Literal["receivable_invoice", "payable_invoice"]
  invoice_id: str | None
  supplier_invoice_id: str | None


async def find_kontantmetod_carry(session: AsyncSession, company_id: Any, entry_id: str) -> KontantmetodCarryRef | None:
  """The invoice the year_end verifikat carries, or None (also when the read fails)."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(
              "SELECT kind, invoice_id::text AS invoice_id, supplier_invoice_id::text AS supplier_invoice_id FROM kontantmetod_cutoff_entries"
              + " WHERE company_id = :c AND journal_entry_id = CAST(:e AS uuid) AND kind IN ('receivable_invoice', 'payable_invoice') LIMIT 1"
            ),
            {"c": str(company_id), "e": entry_id},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    log.warning("carry marker read failed; leaving the decision to the database", companyId=str(company_id), entryId=entry_id, message=pg_error_message(e))
    return None
  if row is None or row["kind"] not in ("receivable_invoice", "payable_invoice"):
    return None
  return KontantmetodCarryRef(entry_id, row["kind"], row["invoice_id"], row["supplier_invoice_id"])


async def kontantmetod_carry_has_settlements(session: AsyncSession, company_id: Any, carry: KontantmetodCarryRef, carry_entry_date: str | None = None) -> bool:
  """Whether the carried invoice has a payment after the carry's date or a posted credit note."""
  customer = carry.kind == "receivable_invoice"
  invoice_id = carry.invoice_id if customer else carry.supplier_invoice_id
  if not invoice_id:
    return False
  payments_sql = (
    "SELECT id FROM invoice_payments WHERE company_id = :c AND invoice_id = CAST(:i AS uuid) AND payment_date > CAST(:d AS text)::date LIMIT 1"
    if customer
    else "SELECT id FROM supplier_invoice_payments WHERE company_id = :c AND supplier_invoice_id = CAST(:i AS uuid)"
    + " AND payment_date > CAST(:d AS text)::date LIMIT 1"
  )
  credits_sql = (
    "SELECT journal_entry_id::text FROM invoices WHERE company_id = :c AND credited_invoice_id = CAST(:i AS uuid)"
    if customer
    else "SELECT registration_journal_entry_id::text FROM supplier_invoices WHERE company_id = :c AND credited_invoice_id = CAST(:i AS uuid)"
  )
  params = {"c": str(company_id), "i": invoice_id, "d": carry_entry_date or "0001-01-01"}
  try:
    async with session.begin_nested():
      paid = (await session.execute(text(payments_sql), params)).first()
      credit_entry_ids = [r[0] for r in await session.execute(text(credits_sql), params) if r[0]]
  except DBAPIError as e:
    log.warning(
      "carry settlement read failed; leaving the decision to the database", companyId=str(company_id), invoiceId=invoice_id, message=pg_error_message(e)
    )
    return False
  if paid is not None:
    return True
  if not credit_entry_ids:
    return False
  try:
    async with session.begin_nested():
      posted = (
        await session.execute(
          text("SELECT id FROM journal_entries WHERE company_id = :c AND id::text IN :ids AND status = 'posted' LIMIT 1").bindparams(
            bindparam("ids", expanding=True)
          ),
          {"c": str(company_id), "ids": credit_entry_ids},
        )
      ).first()
  except DBAPIError as e:
    log.warning(
      "credit note verifikat read failed; leaving the decision to the database", companyId=str(company_id), invoiceId=invoice_id, message=pg_error_message(e)
    )
    return False
  return posted is not None
