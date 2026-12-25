"""Linking a supplier invoice to an existing verifikat: ports of
src/app/api/supplier-invoices/[id]/voucher-candidates/route.ts and [id]/link-to-voucher/route.ts (purchasing.api.01), and
its undo [id]/unlink-voucher/route.ts (purchasing.api.07).

  GET  /supplier-invoices/{id}/voucher-candidates[?voucher=A12]   posted verifikat that could be this invoice's payment
  POST /supplier-invoices/{id}/link-to-voucher                    settle the invoice against one of them (no new verifikat)
  POST /supplier-invoices/{id}/unlink-voucher                     take a plain link back (the verifikat is not touched)

`settlement_side` says which line of a voucher was searched: `ap_debit` (244x debit) or `bank_credit` (19xx credit,
a kontantmetod company's invoice with no registration verifikat). The matching and the link live in invoicing's
lib/invoices/supplier-voucher-matching.ts and supplier-settlement-side.ts.
"""

from typing import Any

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import JSONResponse, Response

from api.bookkeeping.rows import pg_row, pg_value
from api.common.api_schemas.banking import LinkSupplierInvoiceToVoucherSchema, UnlinkSupplierInvoiceFromVoucherSchema, VoucherCandidatesQuerySchema
from api.common.errors import UNDEFINED, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.invoices import service as invoices
from api.invoices import supplier_voucher_unlink
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.invoices.voucher_label import parse_voucher_number
from api.supplier_invoices.router import router


@router.get("/supplier-invoices/{invoice_id}/voucher-candidates", summary="Voucher candidates for a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.voucher_candidates")
async def voucher_candidates(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The candidates the mark-paid dialog's "Befintlig verifikation" tab suggests, with the side that was searched so
  the dialog words its intro and empty state from it.

  A person picks here, so vouchers that have more left than the invoice needs are offered too (a payment of several
  debts): such a candidate carries `link_amount`, the share the dialog proposes when it links it. `?voucher=A12` returns
  only the verifikat named by that number, at any date."""
  try:
    query: dict[str, Any] = zod_output(
      validate_query(request.query_params, VoucherCandidatesQuerySchema, log=ctx.log, operation="supplier_invoice.voucher_candidates")
    )
  except ValidationFailed as failed:
    return failed.response
  voucher_text = query.get("voucher")
  voucher = parse_voucher_number(voucher_text)

  # Only the fields the matcher reads: the supplier's bank details and contacts stay out of the response.
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text("""
              SELECT si.id, si.supplier_invoice_number, si.arrival_number, si.status, si.currency, si.total, si.paid_amount, si.remaining_amount,
                     si.due_date, si.paid_at, si.exchange_rate, si.supplier_id,
                     (SELECT json_build_object('id', s.id, 'name', s.name) FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = :c) AS supplier
                FROM supplier_invoices si WHERE si.id = CAST(:id AS uuid) AND si.company_id = :c
            """),
            {"id": invoice_id, "c": ctx.company_id},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    row = None
  if row is None:
    return error_response_from_code("LINK_SI_VOUCHER_INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  invoice = pg_row(row)

  settlement_side = await invoices.resolve_supplier_settlement_side(ctx.session, ctx.company_id, invoice_id)
  if invoice["status"] not in MATCHABLE_SUPPLIER_INVOICE_STATUSES:
    return JSONResponse({"data": {"candidates": [], "invoice_status": invoice["status"], "settlement_side": settlement_side["side"]}})

  # A search text that names no voucher number has nothing to look up.
  if voucher_text and voucher is None:
    return JSONResponse({"data": {"candidates": [], "settlement_side": settlement_side["side"]}})

  options: dict[str, Any] = {"settlementSide": settlement_side, "includeShared": True}
  if voucher is not None:
    options["voucher"] = voucher
  candidates = await invoices.find_matching_vouchers_for_supplier_invoice(ctx.session, ctx.company_id, invoice, options)
  return JSONResponse({"data": {"candidates": pg_value(candidates), "settlement_side": settlement_side["side"]}})


@router.post("/supplier-invoices/{invoice_id}/link-to-voucher", summary="Link a supplier invoice to a verifikat", response_model=None)
@with_route_context("supplier_invoice.link_to_voucher", require_write=True)
async def link_to_voucher(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Mark a supplier invoice paid (or partially paid) by linking a posted verifikat that already carries its
  settlement (a 244x debit, or a kontantmetod invoice's 19xx credit). Creates no payment verifikat: a
  supplier_invoice_payments row and the invoice's status advance. A voucher without that side is refused
  (LINK_SI_VOUCHER_NO_AP_DEBIT / LINK_SI_VOUCHER_NO_BANK_CREDIT). A deferring company's unbooked invoice is booked
  first by the Bokför step.

  `amount` states the share of the voucher that is this invoice's when the voucher pays several debts; the rest stays
  available (`voucher_remaining`). Without it a voucher that has more left than the invoice needs is refused
  (LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING)."""
  op_log = ctx.log.bind(supplierInvoiceId=invoice_id)
  try:
    body: dict[str, Any] = zod_output(
      await validate_body(request, LinkSupplierInvoiceToVoucherSchema, log=op_log, operation="supplier_invoice.link_to_voucher")
    )
  except ValidationFailed as failed:
    return failed.response

  outcome = await invoices.link_supplier_invoice_to_voucher(
    ctx.session,
    ctx.user.id,
    ctx.company_id,
    {"supplierInvoiceId": invoice_id, "journalEntryId": str(body["journal_entry_id"]), "notes": body.get("notes"), "amount": body.get("amount")},
  )
  if not outcome["ok"]:
    details = outcome.get("details")
    return error_response_from_code(outcome["code"], op_log, request_id=ctx.request_id, details=details if details is not None else UNDEFINED)

  result = outcome["result"]
  return JSONResponse(
    {
      "data": pg_value(
        {
          "invoice_status": result.get("invoiceStatus"),
          "paid_amount": result.get("paidAmount"),
          "remaining_amount": result.get("remainingAmount"),
          "payment_amount": result.get("paymentAmount"),
          "payment_id": result.get("paymentId"),
          "journal_entry_id": result.get("journalEntryId"),
          "voucher_remaining": result.get("voucherRemaining"),
          "reconciled_transaction_id": result.get("reconciledTransactionId"),
          # The registration verifikat booked first (defer_invoice_booking), when it was.
          **({"registration_journal_entry_id": registration} if (registration := result.get("registrationJournalEntryId")) else {}),
        }
      )
    }
  )


@router.post("/supplier-invoices/{invoice_id}/unlink-voucher", summary="Unlink a supplier invoice from a voucher", response_model=None)
@with_route_context("supplier_invoice.unlink_voucher", require_write=True)
async def unlink_voucher(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The undo of link-to-voucher: removes the payment row a link to an existing verifikat wrote (`payment_id`) and gives
  the invoice its amount back, so an invoice linked to the wrong verifikat becomes unpaid again. No journal entry is
  created, changed or deleted.

  Only a plain link is taken back. A payment booked from a bank row, a payment verifikat (storno it instead), a
  kvittning, a foreign-currency invoice and the other refused cases answer with their UNLINK_SI_VOUCHER_* code and change
  nothing."""
  op_log = ctx.log.bind(supplierInvoiceId=invoice_id)
  try:
    body: dict[str, Any] = zod_output(
      await validate_body(request, UnlinkSupplierInvoiceFromVoucherSchema, log=op_log, operation="supplier_invoice.unlink_voucher")
    )
  except ValidationFailed as failed:
    return failed.response

  outcome = await supplier_voucher_unlink.unlink_supplier_invoice_from_voucher(
    ctx.session, ctx.user.id, ctx.company_id, {"supplierInvoiceId": invoice_id, "paymentId": str(body["payment_id"])}
  )
  if not outcome["ok"]:
    details = outcome.get("details")
    return error_response_from_code(outcome["code"], op_log, request_id=ctx.request_id, details=details if details is not None else UNDEFINED)
  result = outcome["result"]
  return JSONResponse(
    {
      "data": pg_value(
        {
          "payment_id": result["paymentId"],
          "journal_entry_id": result["journalEntryId"],
          "unlinked_amount": result["unlinkedAmount"],
          "invoice_status": result["invoiceStatus"],
          "paid_amount": result["paidAmount"],
          "remaining_amount": result["remainingAmount"],
          "document_on_voucher": result["documentOnVoucher"],
        }
      )
    }
  )
