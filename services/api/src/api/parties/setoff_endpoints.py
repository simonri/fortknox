"""The dossier's kvittning routes (ports of src/app/api/parties/[id]/open-items and .../setoffs, parties.api.04):

  GET  /parties/{id}/open-items   the counterparty as one relation: what they owe us, what we owe them, the net
  POST /parties/{id}/setoffs      set off a customer invoice against a supplier invoice of the same counterparty

The rules are api.invoices.counterparty_setoff's, shared with the v1 operation invoices.setoff.book.
"""

from typing import Annotated

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas._shared import Uuid
from api.common.errors import error_response_from_code
from api.common.invariants.zod import IsoDateSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.switches.counterparty_setoff_switch import counterparty_setoff_enabled
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZMoney, ZodModel, ZString, gt, lte, max_len, safe_parse, trim, zod_output
from api.invoices import counterparty_setoff
from api.parties.router import router


class BookSetoffBodySchema(ZodModel):
  invoice_id: Uuid
  supplier_invoice_id: Uuid
  amount: Annotated[ZMoney, gt(0), lte(1_000_000_000)] = OMIT
  setoff_date: IsoDateSchema = OMIT
  note: Annotated[ZString, trim(), max_len(500)] = OMIT
  dry_run: ZBool = OMIT


@router.get("/parties/{party_id}/open-items", summary="A counterparty's open invoices and net balance", response_model=None)
@with_route_context("parties.open-items.get")
async def get_open_items(ctx: RouteContext, party_id: str) -> Response:
  """Its open customer invoices, open supplier invoices, the net per currency and its set-offs, with setoff_enabled
  telling the dossier whether to offer Kvitta. A read of the invoices as they stand, served whatever
  COUNTERPARTY_SETOFF_ENABLED says."""
  if not safe_parse(Uuid, party_id).success:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  balance = await counterparty_setoff.load_counterparty_balance(ctx.session, ctx.company_id, party_id=party_id)
  if balance is None:
    return error_response_from_code("SETOFF_PARTY_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {**balance, "setoff_enabled": counterparty_setoff_enabled()}}, headers={"Cache-Control": "no-store"})


@router.post("/parties/{party_id}/setoffs", summary="Set off a customer invoice against a supplier invoice", response_model=None)
@with_route_context("parties.setoffs.book", require_write=True)
async def book_setoff(request: Request, ctx: RouteContext, party_id: str) -> Response:
  """dry_run answers the preview (what is booked, what each invoice is left with, the net) and writes nothing. Off unless
  COUNTERPARTY_SETOFF_ENABLED."""
  if not counterparty_setoff_enabled():
    return error_response_from_code("SETOFF_DISABLED", ctx.log, request_id=ctx.request_id)
  if not safe_parse(Uuid, party_id).success:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  try:
    body = zod_output(await validate_body(request, BookSetoffBodySchema, log=ctx.log, operation="parties.setoffs.book"))
  except ValidationFailed as failed:
    return failed.response

  # The dossier may show a party that was merged into another; the set-off belongs to the surviving one.
  canonical = await counterparty_setoff.resolve_canonical_parties(ctx.session, ctx.company_id, [party_id])
  canonical_id = canonical.get(party_id)
  if not canonical_id:
    return error_response_from_code("SETOFF_PARTY_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  outcome = await counterparty_setoff.book_counterparty_setoff(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log),
    counterparty_setoff.BookSetoffInput(
      invoice_id=body["invoice_id"],
      supplier_invoice_id=body["supplier_invoice_id"],
      amount=body.get("amount"),
      setoff_date=body.get("setoff_date"),
      note=body.get("note"),
      expected_party_id=canonical_id,
    ),
    dry_run=body.get("dry_run") is True,
  )
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data, "warnings": outcome.warnings}, status_code=201)
