"""The collections (Inkasso) pages' routes (ports of src/app/api/collections/..., invoicing.api.15), registered on the
invoices router:

  GET  /collections/availability                Where the collections entry points stand
  GET  /collections/candidates                  The overdue invoices that can go to collection
  GET  /collections/pending-run                 The pending daily run (Fortknox-only: the browser read it through supabase-js)
  GET  /collections/settlements                 The payouts and the collected payments
  GET  /collections/settlements/{id}            One payout with its lines
  POST /collections/settlements/{id}/book       Book a payout, with a person's accounts for its open lines
  POST /collections/settlements/{id}/duplicate  A person's answer to a possible duplicate
  POST /collections/payments/{id}/book          Book a payment the provider collected
  POST /collections/payments/{id}/rebook        Reverse a collected payment's voucher and book it again

The two crons beside them are api.invoices.jobs' collections_ladder and collections_sync.
"""

from typing import Annotated, Any, Literal

from fastapi import Request
from pydantic import Field
from starlette.responses import Response

from api.common.api_schemas._shared import AccountNumber
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZInt, ZodModel, ZString, gte, max_len, min_len, trim
from api.invoices import (
  collected_payments,
  collections,
  collections_candidates,
  collections_pending_run,
  collections_rebook,
  collections_settlements,
  collections_settlements_view,
)
from api.invoices.endpoints import _is_zod_uuid, _json, router

NO_STORE = {"Cache-Control": "no-store"}


class CollectionCandidatesQuerySchema(ZodModel):
  # "1" lists the invoices that cannot go too, with the checks they fail.
  all: Literal["0", "1"] = OMIT


class _SettlementLineChoice(ZodModel):
  position: Annotated[ZInt, gte(0)]
  account_number: AccountNumber = OMIT
  vat_account_number: AccountNumber = OMIT


class BookSettlementSchema(ZodModel):
  # A person's account for lines the ledger could not place (an unknown line, VAT it does not deduct on its own).
  lines: Annotated[list[_SettlementLineChoice], max_len(200)] = OMIT


class _NotDuplicate(ZodModel):
  resolution: Literal["not_duplicate"]


class _HandledElsewhere(ZodModel):
  resolution: Literal["handled_elsewhere"]
  reason: Annotated[ZString, trim(), min_len(1), max_len(collections_settlements.SETTLEMENT_IGNORED_REASON_MAX)]


ResolveDuplicateSchema = Annotated[_NotDuplicate | _HandledElsewhere, Field(discriminator="resolution")]

SETTLEMENT_REFUSALS = {
  "not_found": "COLLECTION_SETTLEMENT_NOT_FOUND",
  "not_bookable": "COLLECTION_SETTLEMENT_NOT_BOOKABLE",
  "not_possible_duplicate": "COLLECTION_SETTLEMENT_NOT_POSSIBLE_DUPLICATE",
  "busy": "COLLECTION_SETTLEMENT_BUSY",
  "document_unavailable": "COLLECTION_SETTLEMENT_DOCUMENT_PENDING",
  "invalid_reason": "VALIDATION_ERROR",
}

PAYMENT_REFUSALS = {
  "not_found": "COLLECTED_PAYMENT_NOT_FOUND",
  "ignored": "COLLECTED_PAYMENT_IGNORED",
  "not_booked": "COLLECTED_PAYMENT_NOT_BOOKED",
  "settled": "COLLECTED_PAYMENT_SETTLED",
  "busy": "COLLECTED_PAYMENT_BUSY",
  "voucher_not_posted": "COLLECTED_PAYMENT_VOUCHER_NOT_POSTED",
}


def _refused(code: str, ctx: RouteContext) -> Response:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id)


@router.get("/collections/availability", summary="Where the collections entry points stand", response_model=None)
@with_route_context("collections.availability")
async def get_collections_availability(request: Request, ctx: RouteContext) -> Response:
  """Hidden, upgrade, activate or ready, with the provider's name and the open work that keeps a connection in view."""
  availability = await collections.get_collections_availability(ctx.session, ctx.company_id, env=collections.read_collections_env())
  return _json({"data": availability}, headers=NO_STORE)


@router.get("/collections/candidates", summary="List the invoices that can go to collection", response_model=None)
@with_route_context("collections.candidates.list")
async def list_candidates(request: Request, ctx: RouteContext) -> Response:
  """The overdue invoices that pass the handover checks. Listing them begins new work, so the start gates apply."""
  try:
    query = validate_query(request.query_params, CollectionCandidatesQuerySchema, log=ctx.log, operation="collections.candidates.list")
  except ValidationFailed as e:
    return e.response
  refused: Response | None = await collections.collections_route_gate(ctx, "handover", collections.read_collections_env())
  if refused is not None:
    return refused
  connection = await collections.load_live_connection(ctx.session, ctx.company_id)
  if connection is None:
    return _refused("COLLECTIONS_NOT_ACTIVE", ctx)
  provider = await collections.get_collections_provider(connection["route"])
  candidates = await collections_candidates.list_collection_candidates(
    ctx.session,
    company_id=ctx.company_id,
    connection=connection,
    features=provider["features"] if provider else None,
    include_ineligible=query.all == "1",
  )
  return _json({"data": {"candidates": candidates}}, headers=NO_STORE)


@router.get("/collections/pending-run", summary="Get the pending daily collections run", response_model=None)
@with_route_context("collections.pending_run.get")
async def get_pending_collections_run(request: Request, ctx: RouteContext) -> Response:
  """The run waiting for approval with the invoices taken out of it, or null."""
  return _json({"data": await collections_pending_run.load_pending_collections_run(ctx.session, ctx.company_id)}, headers=NO_STORE)


@router.get("/collections/settlements", summary="List the collection payouts", response_model=None)
@with_route_context("collections.settlements.list")
async def list_settlements(request: Request, ctx: RouteContext) -> Response:
  """The payouts and the payments behind them. Reading them serves open work: no start gate."""
  return _json({"data": await collections_settlements_view.load_settlements_overview(ctx.session, ctx.company_id)}, headers=NO_STORE)


@router.get("/collections/settlements/{settlement_id}", summary="Get a collection payout", response_model=None)
@with_route_context("collections.settlements.get")
async def get_settlement(request: Request, ctx: RouteContext, settlement_id: str) -> Response:
  """One payout with its lines and what the ledger could not place."""
  if not _is_zod_uuid(settlement_id):
    return _refused("VALIDATION_ERROR", ctx)
  detail = await collections_settlements_view.load_settlement_detail(ctx.session, ctx.company_id, settlement_id)
  if detail is None:
    return _refused("COLLECTION_SETTLEMENT_NOT_FOUND", ctx)
  return _json({"data": detail}, headers=NO_STORE)


@router.post("/collections/settlements/{settlement_id}/book", summary="Book a collection payout", response_model=None)
@with_route_context("collections.settlements.book", require_write=True)
async def book_settlement(request: Request, ctx: RouteContext, settlement_id: str) -> Response:
  """Book the payout's voucher, first saving the accounts a person chose for the lines the ledger could not place. A payout
  that still has such lines answers needs_mapping with what is missing."""
  if not _is_zod_uuid(settlement_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    body = await validate_body(request, BookSettlementSchema, log=ctx.log, operation="collections.settlements.book")
  except ValidationFailed as e:
    return e.response
  if body.lines:
    chosen = await collections_settlements_view.choose_settlement_line_accounts(
      ctx.session,
      ctx.company_id,
      settlement_id,
      ctx.user.id,
      [{"position": line.position, "accountNumber": line.account_number, "vatAccountNumber": line.vat_account_number} for line in body.lines],
    )
    if not chosen["ok"]:
      return _refused(chosen["code"], ctx)
  result = await collections_settlements.book_settlement(ctx.session, ctx.company_id, settlement_id, user_id=ctx.user.id, log=ctx.log)
  if not result["ok"] and result["outcome"] != "needs_mapping":
    return _refused(SETTLEMENT_REFUSALS[result["outcome"]], ctx)
  settlement = await collections_settlements_view.load_settlement_detail(ctx.session, ctx.company_id, settlement_id)
  if not result["ok"]:
    return _json({"data": {"outcome": "needs_mapping", "reason": result["reason"], "issues": result["issues"], "settlement": settlement}})
  return _json(
    {
      "data": {
        "outcome": "booked",
        "journal_entry_id": result["journalEntryId"],
        "already_booked": result["alreadyBooked"],
        "acknowledged": result["acknowledged"],
        "settlement": settlement,
      }
    }
  )


@router.post("/collections/settlements/{settlement_id}/duplicate", summary="Answer a possible duplicate payout", response_model=None)
@with_route_context("collections.settlements.duplicate", require_write=True)
async def resolve_duplicate(request: Request, ctx: RouteContext, settlement_id: str) -> Response:
  """not_duplicate books the payout; handled_elsewhere, with a reason, takes it off the list."""
  if not _is_zod_uuid(settlement_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    body: Any = await validate_body(request, ResolveDuplicateSchema, log=ctx.log, operation="collections.settlements.duplicate")
  except ValidationFailed as e:
    return e.response
  result = await collections_settlements.resolve_possible_duplicate(
    ctx.session,
    ctx.company_id,
    settlement_id,
    user_id=ctx.user.id,
    resolution=body.resolution,
    reason=body.reason if isinstance(body, _HandledElsewhere) else None,
    log=ctx.log,
  )
  if not result["ok"]:
    return _refused(SETTLEMENT_REFUSALS[result["outcome"]], ctx)
  settlement = await collections_settlements_view.load_settlement_detail(ctx.session, ctx.company_id, settlement_id)
  if result["resolution"] == "handled_elsewhere":
    return _json({"data": {"outcome": "ignored", "settlement": settlement}})
  booking = result["booking"]
  if booking["ok"]:
    return _json(
      {
        "data": {
          "outcome": "booked",
          "journal_entry_id": booking["journalEntryId"],
          "acknowledged": booking["acknowledged"],
          "settlement": settlement,
        }
      }
    )
  if booking["outcome"] != "needs_mapping":
    return _refused(SETTLEMENT_REFUSALS[booking["outcome"]], ctx)
  return _json({"data": {"outcome": "needs_mapping", "reason": booking["reason"], "issues": booking["issues"], "settlement": settlement}})


@router.post("/collections/payments/{payment_id}/book", summary="Book a collected payment", response_model=None)
@with_route_context("collections.payments.book", require_write=True)
async def book_payment(request: Request, ctx: RouteContext, payment_id: str) -> Response:
  """Book a payment the provider collected on its invoice. One a person must look at answers needs_review with the reason."""
  if not _is_zod_uuid(payment_id):
    return _refused("VALIDATION_ERROR", ctx)
  result = await collected_payments.book_collected_payment(ctx.session, ctx.company_id, payment_id, user_id=ctx.user.id, log=ctx.log)
  if not result["ok"]:
    if result["outcome"] != "needs_review":
      return _refused(PAYMENT_REFUSALS[result["outcome"]], ctx)
    return _json({"data": {"outcome": "needs_review", "reason": result["reason"]}})
  return _json({"data": {**_booked(result), "already_booked": result["alreadyBooked"]}})


@router.post("/collections/payments/{payment_id}/rebook", summary="Rebook a collected payment", response_model=None)
@with_route_context("collections.payments.rebook", require_write=True)
async def rebook_payment(request: Request, ctx: RouteContext, payment_id: str) -> Response:
  """Reverse the payment's voucher with a storno and book the payment again as the provider now reports it."""
  if not _is_zod_uuid(payment_id):
    return _refused("VALIDATION_ERROR", ctx)
  result = await collections_rebook.rebook_collected_payment(ctx.session, ctx.company_id, payment_id, user_id=ctx.user.id, log=ctx.log)
  if not result["ok"]:
    return _refused(PAYMENT_REFUSALS[result["outcome"]], ctx)
  booking = result["booking"]
  if booking["ok"]:
    outcome = _booked(booking)
  elif booking["outcome"] == "needs_review":
    outcome = {"outcome": "needs_review", "reason": booking["reason"]}
  else:
    outcome = {"outcome": booking["outcome"]}
  return _json({"data": {"reversed_entry_id": result["reversedEntryId"], "storno_entry_id": result["stornoEntryId"], **outcome}})


def _booked(booking: dict[str, Any]) -> dict[str, Any]:
  return {
    "outcome": "booked",
    "journal_entry_id": booking["journalEntryId"],
    "invoice_payment_id": booking["invoicePaymentId"],
    "write_off_id": booking["writeOffId"],
  }
