"""Bank transaction routes (ports of src/app/api/transactions/[id]/**, banking.api.01):

  PATCH  /transactions/{id}/cash-account     move an unbooked row to another of the company's cash accounts
  POST   /transactions/{id}/attach-document  pin an underlag to a transaction (propagated at once when booked)
  DELETE /transactions/{id}/attach-document  take the pinned underlag off again (refused once on a verifikat)
  POST  /transactions/{id}/book             book a transaction on explicit lines (the booking dialog)
  POST  /transactions/{id}/categorize       categorize: business/private, a category or template, invoice match

Success shapes and failure envelopes are those of the TS routes.
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import MoveTransactionCashAccountSchema
from api.common.api_schemas.salary import AttachDocumentSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.invoices.service import OperationOutcome
from api.onboarding import service as onboarding
from api.transactions import document_attach, manage

router = APIRouter(tags=["transactions"])


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _op_ctx(ctx: RouteContext) -> CashAccountOperationContext:
  return CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.patch("/transactions/{transaction_id}/cash-account", summary="Move a transaction to another cash account", response_model=None)
@with_route_context("transaction.moveCashAccount", require_write=True)
async def move_transaction_cash_account(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Move an unbooked bank transaction to another of the company's cash accounts (addressed by its BAS 19xx ledger
  account): the escape hatch for rows that ingested under the wrong account or none. Only a mutable staging row may
  move: not booked, not confirmed-matched, not anchored through transaction_voucher_links; same currency; a disabled
  unused target is turned back on first (api.transactions.manage, shared with the v1 operation)."""
  blocked = await onboarding.guard_sandbox(ctx.session, ctx.company_id)
  if blocked:
    return blocked
  try:
    body = await validate_body(request, MoveTransactionCashAccountSchema, log=ctx.log, operation="transaction.moveCashAccount")
  except ValidationFailed as failed:
    return failed.response
  outcome = await manage.update_transaction(_op_ctx(ctx), transaction_id, {"account_number": body.account_number})
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": {"id": outcome.data["id"], "cash_account_id": outcome.data["cash_account_id"]}})


def _answer(outcome: OperationOutcome, ctx: RouteContext) -> Response | None:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return None


@router.post("/transactions/{transaction_id}/attach-document", summary="Attach a document to a transaction", response_model=None)
@with_route_context("transaction.attach_document", require_write=True)
async def attach_document(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Pin an unmatched document_attachments row to a bank transaction, before or after it is categorized; on a
  booked transaction the link propagates to the verifikat at once. Idempotent: overwrites any existing link unless
  that one is already räkenskapsinformation (api.transactions.document_attach, shared with v1 and MCP)."""
  try:
    body = await validate_body(request, AttachDocumentSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await document_attach.attach_document_to_transaction(_op_ctx(ctx), transaction_id, str(body.document_id))
  return _answer(outcome, ctx) or _json({"data": outcome.data})


@router.delete("/transactions/{transaction_id}/attach-document", summary="Detach the document from a transaction", response_model=None)
@with_route_context("transaction.detach_document", require_write=True)
async def detach_document(ctx: RouteContext, transaction_id: str) -> Response:
  """Detach the document, releasing the inbox back-link first so the next booking does not re-anchor it. Blocked
  once the document has propagated into a journal entry (BFL 5 kap 6 §): only a storno undoes it then."""
  outcome = await document_attach.detach_document_from_transaction(_op_ctx(ctx), transaction_id)
  return _answer(outcome, ctx) or _json({"data": {"transaction_id": outcome.data["transaction_id"], "document_id": None}})
