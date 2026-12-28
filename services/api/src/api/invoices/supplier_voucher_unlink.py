"""src/lib/invoices/supplier-voucher-unlink.ts: undo a link between a supplier invoice and an existing verifikat.

link_supplier_invoice_to_voucher marks an invoice paid by pointing a supplier_invoice_payments row at a verifikat that is
already in the books. This takes exactly that row back: the row is deleted and the invoice gets its amount back. The
verifikat is right and is never touched, so a storno is the wrong tool for a wrong link.

Every rule lives in the ported RPC (api.supplier_invoices.service.unlink_supplier_invoice_from_voucher): which rows are a
plain link, what is refused and what follows the row. Nothing here decides."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.payment_sync import is_payment_source_type
from api.bookkeeping.rows import pg_error_message
from api.currency.currency_utils import is_ledger_currency
from api.supplier_invoices import service as supplier_invoices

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
  """unlinkSupplierInvoiceFromVoucher over the RPC, `params` {supplierInvoiceId, paymentId}: `{ok: True, result}` with
  result {paymentId, journalEntryId, unlinkedAmount, invoiceStatus, paidAmount, remainingAmount, documentOnVoucher}, or
  `{ok: False, code, details?}` with an UNLINK_SI_VOUCHER_* code (an id Postgres cannot read included:
  UNLINK_SI_VOUCHER_DB_ERROR). `documentOnVoucher`: the invoice's own document sits on the verifikat and stays there, a
  document on a posted verifikat is never moved (BFL 5 kap 6 §)."""
  context = {
    "companyId": str(company_id),
    "userId": str(user_id),
    "supplierInvoiceId": params["supplierInvoiceId"],
    "paymentId": params["paymentId"],
  }
  try:
    async with session.begin_nested():
      result = await supplier_invoices.unlink_supplier_invoice_from_voucher(session, company_id, user_id, params["supplierInvoiceId"], params["paymentId"])
  except DBAPIError as e:
    message = pg_error_message(e)
    log.error("unlink_supplier_invoice_from_voucher RPC error", message=message, **context)  # noqa: TRY400 -- the TS logged the message
    return {"ok": False, "code": "UNLINK_SI_VOUCHER_DB_ERROR", "details": {"reason": message}}
  if not result:
    return {"ok": False, "code": "UNLINK_SI_VOUCHER_DB_ERROR", "details": {"reason": "empty RPC response"}}
  if not result["ok"]:
    return {"ok": False, "code": result["code"], "details": result.get("details")}

  log.info(
    "supplier invoice unlinked from verifikat",
    **{**context, "paymentId": result["payment_id"], "journalEntryId": result["journal_entry_id"], "invoiceStatus": result["invoice_status"]},
  )
  return {
    "ok": True,
    "result": {
      "paymentId": result["payment_id"],
      "journalEntryId": result["journal_entry_id"],
      "unlinkedAmount": result["unlinked_amount"],
      "invoiceStatus": result["invoice_status"],
      "paidAmount": result["paid_amount"],
      "remainingAmount": result["remaining_amount"],
      "documentOnVoucher": result.get("document_on_voucher") is True,
    },
  }
