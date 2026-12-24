"""Bank transaction matching routes (ports of src/app/api/transactions/[id]/{link-journal-entry,match-expense-payout,
match-rot-rut-payout}/route.ts, banking.api.02; match-invoice is in invoice_match_endpoints, match-supplier-invoice in
supplier_match_endpoints, match-batch and bulk-book in batch_endpoints):

  POST /transactions/{id}/link-journal-entry     link a row to an existing posted verifikat (optionally settle an invoice)
  POST /transactions/{id}/match-expense-payout   book an outgoing row as the repayment of registered utlägg
  POST /transactions/{id}/match-rot-rut-payout   book an income row as Skatteverket's ROT/RUT payout

Success shapes and failure envelopes are those of the TS routes.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import LinkTransactionJournalEntrySchema, MatchExpensePayoutSchema, MatchRotRutPayoutSchema
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.expenses import service as expenses
from api.invoices import service as invoices
from api.transactions.endpoints import router as transactions_router
from api.transactions.link_journal_entry import link_transaction_to_journal_entry

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


@router.post("/transactions/{transaction_id}/link-journal-entry", summary="Link a transaction to an existing verifikat", response_model=None)
@with_route_context("transaction.link_journal_entry", require_write=True)
async def link_journal_entry(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Link a bank transaction to an already-posted verifikat without new bookkeeping: the duplicate-payment UI's
  "this voucher already books it". With `invoice_id` also an invoice_payments row on that verifikat and the invoice
  flipped to paid/partially_paid. Never creates a journal entry (api.transactions.link_journal_entry, shared with
  the MCP commit handler)."""
  try:
    body = zod_output(await validate_body(request, LinkTransactionJournalEntrySchema, log=ctx.log, operation="transaction.link_journal_entry"))
  except ValidationFailed as failed:
    return failed.response
  journal_entry_id = str(body["journal_entry_id"])
  invoice_id = str(body["invoice_id"]) if body.get("invoice_id") else None
  tx_log = ctx.log.bind(transactionId=transaction_id, journalEntryId=journal_entry_id, invoiceId=invoice_id)

  params: dict[str, Any] = {"transactionId": transaction_id, "journalEntryId": journal_entry_id}
  if invoice_id is not None:
    params["invoiceId"] = invoice_id
  outcome = await link_transaction_to_journal_entry(ctx.session, ctx.user.id, ctx.company_id, params)

  if not outcome["ok"]:
    details = outcome.get("details")
    # LINK_TX_DB_ERROR is the raw-DB-failure code: the generic INTERNAL_ERROR envelope, as the rest of the API.
    if outcome["code"] == "LINK_TX_DB_ERROR":
      reason = (details or {}).get("reason")
      return error_response(Exception(str(reason if reason is not None else "Database error")), tx_log, request_id=ctx.request_id)
    if details is None:
      return error_response_from_code(outcome["code"], tx_log, request_id=ctx.request_id)
    return error_response_from_code(outcome["code"], tx_log, request_id=ctx.request_id, details=details)

  result = outcome["result"]
  response: dict[str, Any] = {
    "success": True,
    "journal_entry_id": result["journalEntryId"],
    "voucher_label": result["voucherLabel"],
    "invoice_id": result["invoiceId"],
    "invoice_status": result["invoiceStatus"],
    "paid_amount": result["paidAmount"],
    "remaining_amount": result["remainingAmount"],
  }
  # The sale verifikat this link booked first (defer_invoice_booking).
  if result.get("saleJournalEntryId"):
    response["sale_journal_entry_id"] = result["saleJournalEntryId"]
  return _json(response)


@router.post("/transactions/{transaction_id}/match-expense-payout", summary="Match a bank row to an expense payout", response_model=None)
@with_route_context("transaction.match_expense_payout", require_write=True)
async def match_expense_payout(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Book an outgoing bank row as the repayment of one person's registered utlägg (liability -> the row's own 19xx),
  linked to the voucher inside the same RPC transaction so the transfer can never be booked twice. The rules live
  in purchasing's matchExpensePayout, shared with the v1 operation and gnubok_match_expense_payout."""
  try:
    body = zod_output(await validate_body(request, MatchExpensePayoutSchema, log=ctx.log, operation="transaction.match_expense_payout"))
  except ValidationFailed as failed:
    return failed.response
  op_ctx = CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  outcome = await expenses.match_expense_payout(op_ctx, {"transaction_id": transaction_id, "claim_ids": [str(c) for c in body["claim_ids"]]})
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  data = outcome.data
  return _json(
    {
      "success": True,
      "journal_entry_id": data["journal_entry_id"],
      "batch_id": data["batch_id"],
      "voucher_number": data["voucher_number"],
      "total_sek": data["total_sek"],
      "claim_count": data["claim_count"],
      "category": "expense_other",
    }
  )


@router.post("/transactions/{transaction_id}/match-rot-rut-payout", summary="Match a bank row to a ROT/RUT payout", response_model=None)
@with_route_context("transaction.match_rot_rut_payout", require_write=True)
async def match_rot_rut_payout(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Match an income bank row to the ROT/RUT begäran whose payout it is (Debit the row's 19xx, Credit 1513), the row
  linked to the voucher in the same call so the payout can never be booked twice. Skatteverket bundles the beslut it
  pays that day into one transfer: `request_ids` names several begäran, one voucher with one 1513 credit per begäran,
  provided the expected payouts sum to the row exactly (#2239)."""
  try:
    body = zod_output(await validate_body(request, MatchRotRutPayoutSchema, log=ctx.log, operation="transaction.match_rot_rut_payout"))
  except ValidationFailed as failed:
    return failed.response
  requested = body.get("request_ids") if body.get("request_ids") is not None else [body["request_id"]]
  payout_request_ids = list(dict.fromkeys(str(r) for r in requested))
  tx_log = ctx.log.bind(transactionId=transaction_id, payoutRequestIds=payout_request_ids)

  outcome = await invoices.match_transaction_to_rot_rut_payout(
    ctx.session, ctx.user.id, ctx.company_id, {"transactionId": transaction_id, "requestIds": payout_request_ids}, tx_log
  )
  if not outcome["ok"]:
    if outcome["kind"] == "code":
      if outcome.get("details") is None:
        return error_response_from_code(outcome["code"], tx_log, request_id=ctx.request_id)
      return error_response_from_code(outcome["code"], tx_log, request_id=ctx.request_id, details=outcome["details"])
    if outcome["stage"] == "book":
      tx_log.error("failed to book rot/rut payout entry", error=str(outcome["error"]))
    # At stage 'update' the voucher is posted: name it so nobody books the payout twice while repairing the request.
    if outcome.get("journalEntryId"):
      return error_response(outcome["error"], tx_log, request_id=ctx.request_id, details={"journal_entry_id": outcome["journalEntryId"]})
    return error_response(outcome["error"], tx_log, request_id=ctx.request_id)

  tx_log.info(
    "rot/rut payout matched from bank transaction",
    userId=str(ctx.user.id),
    journalEntryId=outcome["journalEntryId"],
    amount=outcome["amount"],
    fullyPaid=outcome["fullyPaid"],
  )
  response: dict[str, Any] = {"success": True, "journal_entry_id": outcome["journalEntryId"]}
  if outcome.get("request"):
    response["request"] = outcome["request"]
  else:
    response["requests"] = outcome["requests"]
  response["category"] = "income_other"
  return _json(response)
