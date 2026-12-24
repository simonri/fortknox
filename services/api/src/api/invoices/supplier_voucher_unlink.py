"""Which of a supplier invoice's payments the detail page offers "Koppla bort" on: port of unlinkablePaymentIds of
src/lib/invoices/supplier-voucher-unlink.ts (ported early by purchasing.delta.03 for GET /supplier-invoices/{id};
unlink_supplier_invoice_from_voucher and its RPC are invoicing.api.27's, a stub here)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.payment_sync import is_payment_source_type
from api.common.port_stub import PortStub
from api.currency.currency_utils import is_ledger_currency

log = structlog.get_logger("supplier-voucher-unlink")


async def unlinkable_payment_ids(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], payments: Sequence[Mapping[str, Any]]) -> list[str]:
  """The payment rows the unlink would take as a plain link to an existing verifikat, judged on what a read can see. A
  hint for the UI only: the unlink decides, under its locks, and also refuses what is not visible here (a kvittning's
  set-off row, a posted kontantmetod cut-off), with a message that says why."""
  if invoice["status"] not in ("paid", "partially_paid") or not is_ledger_currency(invoice["currency"]):
    return []
  candidates = [
    p
    for p in payments
    if p["transaction_id"] is None
    and p["journal_entry_id"] is not None
    and str(p["journal_entry_id"]) != str(invoice["payment_journal_entry_id"])
    and is_ledger_currency(p["currency"])
    and p.get("payment_exchange_rate") is None
    and not (p["notes"] or "").startswith("settlement-evidence")
  ]
  if not candidates:
    return []

  read = await attempt(
    session,
    "SELECT id::text AS id, source_type FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": company_id, "ids": list({str(p["journal_entry_id"]) for p in candidates})},
  )
  if read.error is not None:
    # No hint is better than a wrong one: the action is simply not offered.
    log.warning("could not read the vouchers of payment rows; no unlink is offered", companyId=str(company_id), reason=db_message(read.error))
    return []

  linked = {
    row["id"] for row in read.rows if not is_payment_source_type(row["source_type"]) and row["source_type"] not in ("expense_claim", "counterparty_setoff")
  }
  return [str(p["id"]) for p in candidates if str(p["journal_entry_id"]) in linked]


async def unlink_supplier_invoice_from_voucher(session: AsyncSession, user_id: Any, company_id: UUID | str, params: Mapping[str, Any]) -> dict[str, Any]:
  """unlinkSupplierInvoiceFromVoucher over the RPC unlink_supplier_invoice_from_voucher, `params` {supplierInvoiceId,
  paymentId}: `{ok: True, result}` with result {paymentId, journalEntryId, unlinkedAmount, invoiceStatus, paidAmount,
  remainingAmount, documentOnVoucher}, or `{ok: False, code, details?}` with an UNLINK_SI_VOUCHER_* code (an id Postgres
  cannot read included: UNLINK_SI_VOUCHER_DB_ERROR). Removes the payment row a link to an existing verifikat wrote and
  gives the invoice its amount back; the verifikat is never touched."""
  raise PortStub("src/lib/invoices/supplier-voucher-unlink.ts:unlinkSupplierInvoiceFromVoucher")
