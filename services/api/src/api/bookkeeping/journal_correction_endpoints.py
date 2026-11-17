"""The rättelse routes of a posted verifikat and its followable links (ports of
src/app/api/bookkeeping/journal-entries/[id]/{correct,correct-metadata,strike-lines,recordate,rattelse-log,
references,transactions}/route.ts; bookkeeping.api.02). The rules live in journal_entry_corrections and
storno_service, shared with the v1 operations and the MCP tools."""

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import journal_entry_corrections, journal_entry_references, journal_entry_transactions, storno_service
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.router import router
from api.common.api_schemas.journal import CorrectEntryMetadataSchema, CorrectJournalEntrySchema, RecordateJournalEntrySchema, StrikeLinesSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output

_PREFIX = "/bookkeeping/journal-entries/{entry_id}"
_PRIVATE = {"Cache-Control": "private, no-store"}


def _ctx(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(outcome: OperationOutcome, ctx: RouteContext) -> Response:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


@router.post(f"{_PREFIX}/correct", summary="Correct a posted verifikat (storno + rättelse)", response_model=None)
@with_route_context("bookkeeping.journal-entry.correct", require_write=True)
async def correct_journal_entry(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, CorrectJournalEntrySchema))
  except ValidationFailed as e:
    return e.response
  result = await storno_service.correct_entry(
    ctx.session, ctx.company_id, ctx.user.id, entry_id, body["lines"], description=body.get("description"), allow_deep_chain=body.get("allow_deep_chain")
  )
  return JSONResponse({"data": result})


@router.post(f"{_PREFIX}/correct-metadata", summary="Metadata rättelse of a posted verifikat", response_model=None)
@with_route_context("bookkeeping.journal_entry.correct_metadata", require_write=True)
async def correct_metadata(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  """BFL 5 kap 9 §: the description and/or the date (within the same fiscal period) of a POSTED verifikat, without a
  rättelseverifikation. correct_entry_metadata enforces everything and logs to journal_entry_rattelse_log before the
  carve-out UPDATE; a cross-period move stays on the recordate (storno) flow."""
  try:
    body = zod_output(await validate_body(request, CorrectEntryMetadataSchema))
  except ValidationFailed as e:
    return e.response
  return _answer(await journal_entry_corrections.correct_journal_entry_metadata(_ctx(ctx), entry_id, body), ctx)


@router.post(f"{_PREFIX}/strike-lines", summary="Inline line rättelse of a posted verifikat", response_model=None)
@with_route_context("bookkeeping.journal_entry.strike_lines", require_write=True)
async def strike_lines(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, StrikeLinesSchema))
  except ValidationFailed as e:
    return e.response
  return _answer(await journal_entry_corrections.strike_journal_entry_lines(_ctx(ctx), entry_id, body), ctx)


@router.post(f"{_PREFIX}/recordate", summary="Move a posted verifikat to another date (storno + re-post)", response_model=None)
@with_route_context("bookkeeping.journal-entry.recordate", require_write=True)
async def recordate(request: Request, ctx: RouteContext, entry_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, RecordateJournalEntrySchema))
  except ValidationFailed as e:
    return e.response
  return _answer(await journal_entry_corrections.redate_journal_entry(_ctx(ctx), entry_id, body), ctx)


@router.get(f"{_PREFIX}/rattelse-log", summary="The verifikat's inline rättelse history", response_model=None)
@with_route_context("bookkeeping.journal_entry.rattelse_log")
async def rattelse_log(ctx: RouteContext, entry_id: str) -> Response:
  return _answer(await journal_entry_corrections.get_journal_entry_rattelse_log(_ctx(ctx), entry_id), ctx)


@router.get(f"{_PREFIX}/references", summary="The underlag the verifikat refers to", response_model=None)
@with_route_context("journal_entry.references")
async def references(ctx: RouteContext, entry_id: str) -> Response:
  refs = await journal_entry_references.get_journal_entry_underlag_references(ctx.session, ctx.company_id, entry_id)
  return JSONResponse({"data": {"references": refs}}, headers=_PRIVATE)


@router.get(f"{_PREFIX}/transactions", summary="The bank and skattekonto rows the verifikat was booked from", response_model=None)
@with_route_context("journal_entry.transactions")
async def transactions(ctx: RouteContext, entry_id: str) -> Response:
  refs = await journal_entry_transactions.get_journal_entry_linked_transactions(ctx.session, ctx.company_id, entry_id)
  return JSONResponse({"data": {"transactions": refs}}, headers=_PRIVATE)
