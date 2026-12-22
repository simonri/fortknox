"""Customer card actions (ports of src/app/api/customers/merge/** and the two exclusion routes, parties.api.04):

  POST  /customers/merge                        fold duplicate cards into the card that stays, or preview it (dry_run)
  POST  /customers/merge/undo                   undo a merge within 30 days (the toast's Ångra)
  PATCH /customers/{id}/collections-exclusion   mark a customer "Skicka aldrig till inkasso", or lift the mark
  PATCH /customers/{id}/reminders-exclusion     mark a customer "Skicka aldrig påminnelser", or lift the mark

The exclusions are routes of their own rather than fields on PATCH /customers/{id}: that schema is the v1 customer
contract, which carries no field for a feature that is still dark.
"""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas._shared import Uuid
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZodModel, safe_parse, zod_output
from api.customers.merge import MergeCustomersSchema, merge_customer_cards, undo_customer_card_merge
from api.customers.router import router
from api.invoices import collections
from api.parties.rows import update_returning


class MergeCustomersBodySchema(MergeCustomersSchema):
  # true: answer what would move and write nothing (the dialog's preview).
  dry_run: ZBool = OMIT


class UndoCustomerMergeSchema(ZodModel):
  merge_id: Uuid


class ExclusionBodySchema(ZodModel):
  # true: the mark; false lifts it.
  excluded: ZBool


def _operation(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.post("/customers/merge", summary="Merge duplicate customers into the one that stays", response_model=None)
@with_route_context("customer.merge", require_write=True)
async def merge_customers(request: Request, ctx: RouteContext) -> Response:
  """The same service as v1 POST /customers/merge and the approval of gnubok_merge_customers."""
  try:
    body = zod_output(await validate_body(request, MergeCustomersBodySchema, log=ctx.log, operation="customer.merge"))
  except ValidationFailed as failed:
    return failed.response
  dry_run = body.pop("dry_run", False)
  outcome = await merge_customer_cards(_operation(ctx), body, dry_run=dry_run)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": outcome.preview if outcome.dry_run else outcome.data, "dry_run": outcome.dry_run})


@router.post("/customers/merge/undo", summary="Undo a customer merge", response_model=None)
@with_route_context("customer.merge_undo", require_write=True)
async def undo_customer_merge(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, UndoCustomerMergeSchema, log=ctx.log, operation="customer.merge_undo"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await undo_customer_card_merge(_operation(ctx), body["merge_id"])
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": outcome.data})


async def _mark(ctx: RouteContext, customer_id: str, column: str, excluded: bool) -> Response:
  updated = await update_returning(ctx.session, "customers", {column: excluded}, {"id": customer_id, "company_id": ctx.company_id})
  if updated.error is not None:
    raise updated.error
  if not updated.rows:
    return error_response_from_code("CUSTOMER_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  customer: dict[str, Any] = updated.rows[0]
  return JSONResponse({"data": {"id": str(customer["id"]), column: customer[column] is True}})


@router.patch("/customers/{customer_id}/collections-exclusion", summary="Keep a customer out of collections", response_model=None)
@with_route_context("customer.collections_exclusion", require_write=True)
async def set_collections_exclusion(request: Request, ctx: RouteContext, customer_id: str) -> Response:
  """The daily collections batch never proposes a marked customer's invoices, and a handover or a start from the invoice
  is refused (eligibility block debtor_excluded); cases already open carry on. Answers only while collections is
  offered to the company (the customer_exclusion start path), before activation too."""
  if not safe_parse(Uuid, customer_id).success:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  try:
    body = zod_output(await validate_body(request, ExclusionBodySchema, log=ctx.log, operation="customer.collections_exclusion"))
  except ValidationFailed as failed:
    return failed.response
  refused = await collections.collections_route_gate(ctx, "customer_exclusion", collections.read_collections_env())
  if refused is not None:
    return refused
  return await _mark(ctx, customer_id, "collections_excluded", body["excluded"])


@router.patch("/customers/{customer_id}/reminders-exclusion", summary="Keep a customer out of payment reminders", response_model=None)
@with_route_context("customer.reminders_exclusion", require_write=True)
async def set_reminders_exclusion(request: Request, ctx: RouteContext, customer_id: str) -> Response:
  """The reminder policy then skips every invoice of the customer, in the daily batch and when a person picks one."""
  if not safe_parse(Uuid, customer_id).success:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  try:
    body = zod_output(await validate_body(request, ExclusionBodySchema, log=ctx.log, operation="customer.reminders_exclusion"))
  except ValidationFailed as failed:
    return failed.response
  return await _mark(ctx, customer_id, "reminders_excluded", body["excluded"])
