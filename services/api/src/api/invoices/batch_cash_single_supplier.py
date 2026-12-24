"""A samlingsbetalning of ONE supplier invoice that kontantmetoden left unbooked (PH 243), port of
src/lib/invoices/batch-cash-single-supplier.ts (invoicing.api.21; ported early by banking.delta.15 for match-batch).

It is booked by the single bank match the dashboard's dialog books (book_supplier_bank_match), so there is no second
kontantmetoden booking. Under kontantmetoden a registered supplier invoice has no verifikat: the cost and the ingående moms
are booked when it is paid. match_batch_allocate clears 2440 and carries kontantmetoden lines for customer invoices only, so
it refused this payment. One invoice on one bank row is exactly the single match, so the batch hands it there: the same plan,
the same lines for the dry run the approver sees, and the same function for the commit, with every guard it runs.

Only that shape is handed over (api.transactions.match_batch.single_supplier_allocation): one supplier allocation and no fee
or debt rows, the whole row. Several unbooked supplier invoices on one payment still refuse.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.bookkeeping import chart_vat_treatments
from api.bookkeeping import supplier_bank_match_entry as bank_match
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.rows import pg_row
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common.port_stub import PortStub
from api.invoices import book_supplier_bank_match as supplier_match
from api.invoices import service as invoices
from api.invoices.service import OperationOutcome
from api.money import to_double

_TOLERANCE = 0.005


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


async def _read(ctx: OperationContext, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
  async with ctx.session.begin_nested():
    row = (await ctx.session.execute(text(sql), {**params, "c": ctx.company_id})).mappings().one_or_none()
  return pg_row(row) if row else None


async def settle_single_supplier_payment(ctx: OperationContext, transaction_id: str, allocation: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """settleSingleSupplierPayment: `ok` with the batch's own result, or `preview` on a dry run."""
  try:
    transaction = await _read(ctx, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id})
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)
  if transaction is None:
    return _refused("BATCH_TX_NOT_FOUND")
  if transaction["amount"] == 0:
    return _refused("BATCH_TX_ZERO_AMOUNT")
  if transaction["amount"] > 0:
    return _refused("BATCH_DIRECTION_MISMATCH")
  if transaction["supplier_invoice_id"]:
    return _refused("MATCH_SI_TX_ALREADY_LINKED", {"existingSupplierInvoiceId": transaction["supplier_invoice_id"]})

  # The batch's own sum rule: the allocation is the whole row.
  tx_abs = abs(transaction["amount"])
  sums = {"total_allocated": allocation["amount"], "transaction_amount": tx_abs}
  over = to_double(allocation["amount"]) - to_double(tx_abs)
  if over > _TOLERANCE:
    return _refused("BATCH_AMOUNT_EXCEEDS_TX", sums)
  if -over > _TOLERANCE:
    return _refused("BATCH_AMOUNT_BELOW_TX", sums)

  supplier_invoice_id = str(allocation["supplier_invoice_id"])
  try:
    invoice = await _read(
      ctx,
      """
      SELECT si.*, (SELECT to_jsonb(s) FROM suppliers s WHERE s.id = si.supplier_id) AS supplier,
             COALESCE((SELECT json_agg(to_jsonb(it) ORDER BY it.sort_order, it.created_at, it.id)
                       FROM supplier_invoice_items it WHERE it.supplier_invoice_id = si.id), '[]'::json) AS items
      FROM supplier_invoices si WHERE si.id = CAST(:id AS uuid) AND si.company_id = :c
      """,
      {"id": supplier_invoice_id},
    )
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)
  if invoice is None:
    return _refused("BATCH_SUPPLIER_INVOICE_NOT_FOUND", {"missing": [supplier_invoice_id]})
  if invoice["status"] in ("paid", "credited"):
    return _refused("BATCH_SUPPLIER_INVOICE_NOT_OPEN", {"supplier_invoice_id": invoice["id"], "status": invoice["status"]})

  if dry_run:
    return await _preview(ctx, transaction, invoice, allocation)

  booked = await supplier_match.book_supplier_bank_match(
    ctx.session,
    {
      "transaction": transaction,
      "invoice": invoice,
      "userId": ctx.user_id,
      "companyId": ctx.company_id,
      "log": ctx.log,
      "match": {"action": "matched", "method": "batch_single_supplier", "confidence": 1.0},
      "linkBasis": {"basis": "user_confirmed"},
    },
  )
  if not booked["ok"]:
    if booked.get("error") is not None:
      return OperationOutcome(ok=False, code=booked["code"], error=booked["error"])
    return _refused(booked["code"], booked.get("details"))

  entry_id = str(booked["journalEntryId"])
  try:
    voucher = await _read(ctx, "SELECT voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": entry_id})
  except DBAPIError:
    voucher = None
  voucher = voucher or {}
  plan = booked["plan"]
  data: dict[str, Any] = {
    "journal_entry_id": entry_id,
    "voucher_series": voucher.get("voucher_series") or "",
    "voucher_number": voucher.get("voucher_number") or 0,
    "allocations": [
      {
        "kind": "supplier_invoice",
        "supplier_invoice_id": invoice["id"],
        "payment_id": booked["paymentRowId"],
        "status": "paid" if plan["newStatus"] == "paid" else "partially_paid",
        "paid_amount": plan["newPaidAmount"],
        "remaining_amount": plan["newRemaining"],
        "amount": allocation["amount"],
      }
    ],
    "total_allocated": allocation["amount"],
    "leftover": 0,
  }
  if booked["registrationJournalEntryId"]:
    data["registration_journal_entry_ids"] = {invoice["id"]: booked["registrationJournalEntryId"]}
  return OperationOutcome(ok=True, data=data)


async def _preview(ctx: OperationContext, transaction: Mapping[str, Any], invoice: Mapping[str, Any], allocation: Mapping[str, Any]) -> OperationOutcome:
  """The lines the dashboard's preview shows for the same row and invoice, on the account the commit credits."""
  try:
    payment_account = await resolve_settlement_account(ctx.session, ctx.company_id, transaction["cash_account_id"], ctx.log)
  except PortStub:
    raise
  except Exception as err:
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=err)
  fx = await supplier_match.supplier_bank_match_fx(ctx.session, ctx.company_id, invoice, transaction, dry_run=True)
  planned = invoices.plan_supplier_bank_match({"invoice": invoice, "transaction": transaction, "accountingMethod": "cash", **fx})
  if not planned["ok"]:
    return _refused(planned["code"], planned["details"])
  booking = planned["plan"]["booking"]
  # The momskoder the cash booking reads for a reverse-charge invoice.
  treatments = (
    await chart_vat_treatments.fetch_chart_vat_treatments(ctx.session, ctx.company_id) if booking["kind"] == "cash" and invoice.get("reverse_charge") else None
  )
  try:
    built = bank_match.build_supplier_bank_match_lines(invoice, booking, payment_account, treatments)
  except PortStub:
    raise
  except Exception as err:
    if getattr(err, "code", None) == "SI_FX_RATE_MISSING":
      return _refused("SI_FX_RATE_MISSING", {"invoice_currency": invoice["currency"]})
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=err)
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "transaction_id": transaction["id"],
      "transaction_description": transaction["merchant_name"] or transaction["description"] or None,
      "transaction_amount": transaction["amount"],
      "transaction_currency": transaction["currency"] if transaction["currency"] is not None else "SEK",
      "transaction_date": transaction["date"],
      "allocations_count": 1,
      "allocations_kind": "supplier_invoice",
      "total_allocated": allocation["amount"],
      "expected_entry_date": transaction["date"],
      "expected_description": built["description"],
      "expected_lines": [
        {
          "account_number": line["account_number"],
          "description": line.get("line_description") if line.get("line_description") is not None else "",
          "debit": line["debit_amount"],
          "credit": line["credit_amount"],
        }
        for line in built["lines"]
      ],
      "expected_lines_balanced": line_balance(built["lines"]).balanced,
      "expected_fx": "none",
      # Kontantmetoden: the cost and the moms are booked here, at payment.
      "books_cost_at_payment": booking["kind"] == "cash",
    },
  )
