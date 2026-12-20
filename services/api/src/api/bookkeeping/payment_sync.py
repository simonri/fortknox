"""Revert the business-level paid state behind a reversed or deleted payment verifikat (port of
lib/bookkeeping/payment-sync.ts, ported early by bookkeeping.api.01: reverseEntry calls it).

Every Supabase call whose error the TS logged and moved past runs in a savepoint here, so a refused write is logged and
the caller's transaction goes on.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices import service as invoicing
from api.money import round_ore, sum_ore

log = structlog.get_logger("payment-sync")

PAYMENT_SOURCE_TYPES = ("invoice_paid", "invoice_cash_payment", "supplier_invoice_paid", "supplier_invoice_cash_payment")


def is_payment_source_type(source_type: str | None) -> bool:
  return bool(source_type) and source_type in PAYMENT_SOURCE_TYPES


def is_customer_payment_source_type(source_type: str | None) -> bool:
  """Customer-side payment vouchers only (supplier payments are reverted inside delete_last_voucher itself)."""
  if not source_type or not is_payment_source_type(source_type):
    return False
  return not source_type.startswith("supplier_invoice")


@dataclass(frozen=True, slots=True)
class PaymentEntryLinks:
  # This invoice's payment rows on the entry (one in practice; summed): {id, amount, transaction_id}.
  payment_rows: list[dict[str, Any]]
  # Bank rows whose journal_entry_id pointer names the entry.
  transaction_ids: list[str]


async def load_payment_entry_links(session: AsyncSession, company_id: UUID | str, entry: dict[str, Any]) -> PaymentEntryLinks | None:
  """The payment rows and bank rows a payment entry is linked to, read while the voucher still exists; None for an
  entry that is not a payment. Raises on a read error."""
  if not is_payment_source_type(entry.get("source_type")) or not entry.get("source_id"):
    return None
  is_supplier = entry["source_type"].startswith("supplier_invoice")
  table, column = ("supplier_invoice_payments", "supplier_invoice_id") if is_supplier else ("invoice_payments", "invoice_id")
  async with session.begin_nested():
    payment_rows = (
      (
        await session.execute(
          text(
            f"SELECT id::text AS id, amount, transaction_id::text AS transaction_id{'' if is_supplier else ', source'} FROM {table}"
            + f" WHERE journal_entry_id = CAST(:je AS uuid) AND {column} = CAST(:src AS uuid) AND company_id = :c"
          ),
          {"je": str(entry["id"]), "src": str(entry["source_id"]), "c": str(company_id)},
        )
      )
      .mappings()
      .all()
    )
    transactions = (
      await session.execute(
        text("SELECT id::text FROM transactions WHERE company_id = :c AND journal_entry_id = CAST(:je AS uuid)"),
        {"c": str(company_id), "je": str(entry["id"])},
      )
    ).scalars()
    transaction_ids = list(transactions)
  return PaymentEntryLinks(payment_rows=[dict(r) for r in payment_rows], transaction_ids=transaction_ids)


def _overdue(due_date: Any) -> bool:
  # `new Date(due_date) < new Date()`: a date-only string is UTC midnight.
  if not due_date:
    return False
  due = due_date if isinstance(due_date, datetime) else datetime.fromisoformat(str(due_date)).replace(tzinfo=UTC)
  return due < datetime.now(UTC)


async def _single(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
  """(row, failed): `.single()` with PGRST116 (no row) read as no row, any other error as failed."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None, True
  return (dict(row) if row is not None else None), False


async def sync_invoice_status_from_payment_entry(
  session: AsyncSession, company_id: UUID | str, entry: dict[str, Any], links: PaymentEntryLinks | None = None, options: Mapping[str, Any] | None = None
) -> None:
  """Revert the paid status of the invoice or supplier invoice a payment verifikat was attached to, delete its payment
  rows and release its bank rows. Safe with any entry: a non-payment returns at once. `links` must be loaded before a
  delete; omitted, they are loaded here (correct while the entry still exists, as for storno)."""
  if not is_payment_source_type(entry.get("source_type")) or not entry.get("source_id"):
    return
  entry_id = str(entry["id"])
  source_id = str(entry["source_id"])
  resolved = links
  if resolved is None:
    try:
      resolved = await load_payment_entry_links(session, company_id, entry)
    except DBAPIError as load_error:
      log.error(
        "Failed to read payment links for payment reversal: aborting status sync", error=repr(load_error), companyId=str(company_id), journalEntryId=entry_id
      )
      return
  if resolved is None:
    return
  # options at f55bc8614 (taken early by bookkeeping.delta.20 for the reversal hooks): the storno of a correction
  # reverts only when the correction carries payment rows; the collections rebook's storno leaves the collected rows.
  options = options or {}
  if options.get("require_payment_row") and not resolved.payment_rows:
    return
  payment_row_ids = [r["id"] for r in resolved.payment_rows]
  reversed_amount = sum_ore(Decimal(str(r["amount"])) for r in resolved.payment_rows) if resolved.payment_rows else None
  release_transaction_ids = [*resolved.transaction_ids, *(r["transaction_id"] for r in resolved.payment_rows)]
  params = {"id": source_id, "c": str(company_id)}

  if entry["source_type"].startswith("supplier_invoice"):
    supplier_invoice, failed = await _single(
      session, "SELECT paid_amount, total, due_date FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = :c", params
    )
    if failed:
      log.error(
        "Failed to read supplier invoice for payment reversal: aborting status sync",
        companyId=str(company_id),
        journalEntryId=entry_id,
        supplierInvoiceId=source_id,
      )
      return
    if supplier_invoice is not None:
      paid = Decimal(supplier_invoice["paid_amount"] or 0)
      payment_amount = reversed_amount if reversed_amount is not None else paid
      new_paid = round_ore(paid - payment_amount)
      new_remaining = round_ore(Decimal(supplier_invoice["total"] or 0) - max(Decimal(0), new_paid))
      new_status = "partially_paid" if new_paid > 0 else ("overdue" if _overdue(supplier_invoice["due_date"]) else "approved")
      try:
        async with session.begin_nested():
          await session.execute(
            text("""
              UPDATE supplier_invoices SET status = :status, paid_amount = :paid, remaining_amount = :remaining, paid_at = NULL,
                     payment_journal_entry_id = NULL
               WHERE id = CAST(:id AS uuid) AND company_id = :c
            """),
            {**params, "status": new_status, "paid": max(Decimal(0), new_paid), "remaining": new_remaining},
          )
      except DBAPIError as e:
        log.error(
          "Failed to restore supplier invoice for payment reversal: aborting status sync",
          error=repr(e),
          companyId=str(company_id),
          journalEntryId=entry_id,
          supplierInvoiceId=source_id,
        )
        return
    await _delete_payment_rows(session, company_id, "supplier_invoice_payments", payment_row_ids, entry_id)
    await _release_linked_transactions(session, company_id, entry_id, release_transaction_ids, "supplier_invoice_id")
    return

  customer_invoice, failed = await _single(
    session,
    "SELECT paid_amount, total, due_date, deduction_total, deduction_reclaimed_total FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = :c",
    params,
  )
  if failed:
    log.error("Failed to read invoice for payment reversal: aborting status sync", companyId=str(company_id), journalEntryId=entry_id, invoiceId=source_id)
    return
  if customer_invoice is not None:
    paid = Decimal(customer_invoice["paid_amount"] or 0)
    payment_amount = reversed_amount if reversed_amount is not None else paid
    new_paid = round_ore(paid - payment_amount)
    safe_paid = max(Decimal(0), new_paid)
    outstanding = invoicing.invoice_customer_outstanding(
      {
        "total": customer_invoice["total"],
        "deduction_total": customer_invoice["deduction_total"] or 0,
        "deduction_reclaimed_total": customer_invoice["deduction_reclaimed_total"] or 0,
      },
      safe_paid,
    )
    new_remaining = max(Decimal(0), Decimal(outstanding))
    revert_status = "partially_paid" if new_paid > 0 else ("overdue" if _overdue(customer_invoice["due_date"]) else "sent")
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE invoices SET status = :status, paid_at = NULL, paid_amount = :paid, remaining_amount = :remaining
             WHERE id = CAST(:id AS uuid) AND company_id = :c AND status IN ('paid', 'partially_paid')
          """),
          {**params, "status": revert_status, "paid": safe_paid, "remaining": new_remaining},
        )
    except DBAPIError as e:
      log.error(
        "Failed to restore invoice for payment reversal: aborting status sync",
        error=repr(e),
        companyId=str(company_id),
        journalEntryId=entry_id,
        invoiceId=source_id,
      )
      return
  removed_payment_row_ids = (
    [r["id"] for r in resolved.payment_rows if r.get("source") != "collections"] if options.get("leave_collected_payment_rows") else payment_row_ids
  )
  await _delete_payment_rows(session, company_id, "invoice_payments", removed_payment_row_ids, entry_id)
  await _release_linked_transactions(session, company_id, entry_id, release_transaction_ids, "invoice_id")


async def _delete_payment_rows(session: AsyncSession, company_id: UUID | str, table: str, payment_row_ids: list[str], entry_id: str) -> None:
  if not payment_row_ids:
    return
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"DELETE FROM {table} WHERE company_id = :c AND id::text IN :ids").bindparams(bindparam("ids", expanding=True)),
        {"c": str(company_id), "ids": payment_row_ids},
      )
  except DBAPIError as e:
    log.error(
      "Failed to delete payment rows of reversed payment voucher",
      error=repr(e),
      companyId=str(company_id),
      journalEntryId=entry_id,
      table=table,
      paymentRowIds=payment_row_ids,
    )


async def _release_linked_transactions(
  session: AsyncSession, company_id: UUID | str, entry_id: str, transaction_ids: list[str | None], invoice_column: str
) -> None:
  """Detach the bank rows still pointing at a reversed payment voucher, so the line returns to the inbox."""
  tx_ids = list(dict.fromkeys(i for i in transaction_ids if i))
  if not tx_ids:
    return
  try:
    async with session.begin_nested():
      released = (
        await session.execute(
          text(
            f"UPDATE transactions SET journal_entry_id = NULL, {invoice_column} = NULL, is_business = NULL, category = NULL"
            + " WHERE company_id = :c AND id::text IN :ids RETURNING id::text"
          ).bindparams(bindparam("ids", expanding=True)),
          {"c": str(company_id), "ids": tx_ids},
        )
      ).scalars()
      released_ids = list(released)
  except DBAPIError as e:
    log.error(
      "Failed to release transactions of reversed payment voucher", error=repr(e), companyId=str(company_id), journalEntryId=entry_id, transactionIds=tx_ids
    )
    return
  if released_ids:
    log.info(
      "Released bank transactions from reversed payment voucher",
      companyId=str(company_id),
      journalEntryId=entry_id,
      invoiceColumn=invoice_column,
      transactionIds=released_ids,
    )
