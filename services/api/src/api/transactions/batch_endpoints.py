"""Batch transaction routes (ports of src/app/api/transactions/suggest-categories/route.ts,
src/app/api/transactions/bulk-book/route.ts and src/app/api/transactions/[id]/match-batch/route.ts, banking.api.02):

  POST /transactions/suggest-categories   the booking proposals for up to 50 transactions, plus the assistant's reads
  POST /transactions/bulk-book            N same-date rows on one samlingsverifikat (link, template or manual lines)
  POST /transactions/{id}/match-batch     one bank row across N customer OR N supplier invoices

The rules live in the shared services (api.transactions.propose, .bulk_book, .match_batch), as in the TS.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_warnings_guard import record_voucher_warnings_acknowledged
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import DashboardBulkBookSchema, MatchBatchSchema
from api.common.errors import error_response_from_code
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.transactions import filed_vat_bulk_book, match_batch, salary_run_payouts
from api.transactions.bulk_book import bulk_book_transactions
from api.transactions.endpoints import router as transactions_router
from api.transactions.propose import propose_for_transactions

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router


def _json(data: Any, status_code: int = 200) -> Response:
  """NextResponse.json: JSON.stringify of the body, so a lone surrogate (a description cut inside a surrogate pair by
  slice(0, 40)) is written as its escape instead of failing the UTF-8 encode, and -0 reads as 0."""
  return Response(js_stringify(to_js_value(jsonable_encoder(data))), status_code=status_code, media_type="application/json")


@router.post("/transactions/suggest-categories", summary="Suggest booking proposals for transactions", response_model=None)
@with_route_context("transaction.suggest_categories")
async def suggest_categories(request: Request, ctx: RouteContext) -> Response:
  """The booking proposals for a batch of transactions (propose_for_transactions), keyed by transaction id, plus the
  assistant's fresh stored reads and the company's one-click switch the page decides a row's Bokför with
  (`direct_booking`). Batch size limited to 50.

  `salary_payouts` names the rows a booked salary run already pays out, with the run's verifikat: the row is matched to
  that verifikat, never booked again (crm#1685). Only rows with a cash account, since the match names the bank account.
  Best effort: the proposals never wait on it."""
  body = json_parse(await request.body())
  if body is None:
    # `const { transaction_ids } = await request.json()` throws on a JSON null (an error answer, not the 400).
    raise TypeError("Cannot destructure property 'transaction_ids' of null")
  transaction_ids = body.get("transaction_ids") if isinstance(body, dict) else None
  if not isinstance(transaction_ids, list) or len(transaction_ids) == 0:
    return JSONResponse({"error": "transaction_ids is required"}, status_code=400)

  ids = transaction_ids[:50]
  try:
    async with ctx.session.begin_nested():
      transactions = [
        pg_row(r)
        for r in (
          await ctx.session.execute(
            text("SELECT * FROM transactions WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"), {"c": ctx.company_id, "ids": ids}
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError:
    return JSONResponse({"error": "Failed to fetch transactions"}, status_code=500)

  proposed = await propose_for_transactions(ctx.session, ctx.company_id, transactions)
  try:
    async with ctx.session.begin_nested():
      links = (await salary_run_payouts.find_salary_run_payouts(ctx.session, ctx.company_id, transactions)).links
  except Exception as err:
    ctx.log.warning("salary run payouts read failed; the proposals stand", error=str(err))
    links = {}
  salary_payouts = {str(tx["id"]): links[str(tx["id"])] for tx in transactions if str(tx["id"]) in links and tx["cash_account_id"]}
  return _json(
    {
      "template_suggestions": proposed["proposals"],
      "assistant_reads": proposed["assistant_reads"],
      "direct_booking": proposed["direct_booking"],
      "salary_payouts": salary_payouts,
    }
  )


@router.post("/transactions/bulk-book", summary="Bulk-book transactions on one samlingsverifikation", response_model=None)
@with_route_context("transaction.bulk_book", require_write=True)
async def bulk_book(request: Request, ctx: RouteContext) -> Response:
  """Bulk-book N bank transactions on the same date into one combined verifikat (samlingsverifikation per BFL 5 kap
  6§): link them to an existing voucher, expand a booking template, or pass manual lines. The rules live in
  api.transactions.bulk_book, shared with the v1 door.

  A new samlingsverifikat dated in a momsperiod whose declaration is filed, with lines that declaration reads, is asked
  about first: 409 BULK_BOOK_VAT_PERIOD_FILED with the warning in details.warnings, until the same request comes back
  with confirm_filed_vat_period. The booking made past it is recorded on the verifikat."""
  try:
    body = zod_output(await validate_body(request, DashboardBulkBookSchema, log=ctx.log, operation="transaction.bulk_book"))
  except ValidationFailed as failed:
    return failed.response
  confirmed_filed_vat = body.pop("confirm_filed_vat_period", None)
  op_ctx = CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  # Asked on every send, so a booking confirmed past it is known as one.
  filed_vat = await filed_vat_bulk_book.filed_period_bulk_book_warning(op_ctx, body)
  if filed_vat and not confirmed_filed_vat:
    return error_response_from_code("BULK_BOOK_VAT_PERIOD_FILED", ctx.log, request_id=ctx.request_id, details={"warnings": [filed_vat]})

  outcome = await bulk_book_transactions(ctx.session, ctx.company_id, ctx.user.id, ctx.log, body, via="bulk_book_force")
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  data = outcome.data
  if filed_vat and data["mode"] == "create_new":
    await record_voucher_warnings_acknowledged(
      ctx.session,
      company_id=ctx.company_id,
      user_id=ctx.user.id,
      journal_entry_id=str(data["journal_entry_id"]),
      warnings=[filed_vat],
      door="dashboard_bulk_book",
      log=ctx.log,
    )
  return _json({"data": data})


@router.post("/transactions/{transaction_id}/match-batch", summary="Allocate a transaction across several invoices", response_model=None)
@with_route_context("transaction.match_batch", require_write=True)
async def match_batch_route(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Allocate one bank transaction across N customer OR N supplier invoices: one samlingsverifikat and N payment rows
  through the match_batch_allocate RPC. The rules live in api.transactions.match_batch, shared with the v1 door.

  ?dry_run=true answers the verifikat the request would post (expected_lines, the bank leg on the row's own account)
  and writes nothing, as v1's dry run does: the dialog's voucher preview for fee rows."""
  try:
    body = zod_output(await validate_body(request, MatchBatchSchema, log=ctx.log, operation="transaction.match_batch"))
  except ValidationFailed as failed:
    return failed.response
  dry_run = request.query_params.get("dry_run") == "true"
  # match_batch does not book these rows until match-batch.ts is ported at f55bc8614 (banking.delta.19): such a batch
  # answers the refusal it has without them, and is refused where it would otherwise book and drop them.
  extra_rows = any(body.get(key) for key in ("fees", "supplier_debts", "customer_receivables"))
  outcome = await match_batch.match_transaction_batch(
    ctx.session, ctx.company_id, ctx.user.id, ctx.log, transaction_id, body, dry_run=dry_run or extra_rows, via="dashboard_force"
  )
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log.bind(transactionId=transaction_id), ctx.request_id)
  if extra_rows:
    return error_response_from_code("NOT_IMPLEMENTED", ctx.log, request_id=ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": outcome.data})
