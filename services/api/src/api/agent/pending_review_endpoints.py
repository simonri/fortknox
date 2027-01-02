# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""What the review of one proposal reads beside the queue (ports of src/app/api/pending-operations/[id]/{items,verifikat}/route.ts):

GET   /pending-operations/{id}/items      a daily batch (collections or reminders) as its review dialog shows it
PATCH /pending-operations/{id}/items      take invoices out of it before approving it ("Bocka ur dem du inte vill skicka")
GET   /pending-operations/{id}/verifikat  the verifikat approving the proposal would post, worked out now and nothing written, for a proposal
                                          whose rows are built at the click: the card beside its Godkänn in Rutin asks for them when it opens

The commit route takes no item list, so the PATCH is how the dialog narrows the batch: removal only, by the owner or an administrator, the
people who may approve it. The staged params stay frozen: a removal is a row of its own (api.agent.pending_operation_items, which also writes
the audit row with the person), and the commit sends the staged items less the removed ones.
"""

from typing import Annotated, Any, Final

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import repository
from api.agent.daily_batches import daily_batch_type_of
from api.agent.pending.approval_verifikat import approval_verifikat, verifikat_built_at_approval
from api.agent.pending_operation_items import BatchItemsRefused, remove_collection_batch_items
from api.agent.router import router
from api.common.errors import error_response_from_code
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, max_len, min_len, safe_parse, uuid, zod_output
from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE, BatchParamsSchema, remaining_batch_items
from api.invoices.collections_batch_removals import load_batch_removals
from api.invoices.reminders_batch import REMINDER_BATCH_ITEM_KIND, REMINDER_BATCH_TYPE, ReminderBatchParamsSchema, remaining_reminder_items
from api.operations.types import OperationContext


class NarrowBody(ZodModel):
  # The invoices to take out of the batch. Removal only: nothing can be added here.
  remove_invoice_ids: Annotated[list[Annotated[ZString, uuid()]], min_len(1), max_len(500)]


_NOT_FOUND_CODE: Final = {COLLECTIONS_BATCH_TYPE: "COLLECTION_BATCH_NOT_FOUND", REMINDER_BATCH_TYPE: "REMINDER_BATCH_NOT_FOUND"}


def _refuse(ctx: RouteContext, code: str) -> Response:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id)


async def _daily_batch(ctx: RouteContext, operation_id: str) -> dict[str, Any] | None:
  """The company's operation when it is a daily batch."""
  op = await repository.pending_operation(ctx.session, ctx.company_id, operation_id)
  return op if op and daily_batch_type_of(op["operation_type"]) else None


async def _batch_view(ctx: RouteContext, op: dict[str, Any]) -> Response:
  """The staged items less the removed ones, the excluded, and the removals (of a reminder batch: which invoices were taken out)."""
  is_reminders = op["operation_type"] == REMINDER_BATCH_TYPE
  parsed = safe_parse(ReminderBatchParamsSchema if is_reminders else BatchParamsSchema, op["params"])
  if not parsed.success:
    return _refuse(ctx, "VALIDATION_ERROR")
  batch = parsed.data
  removals = await load_batch_removals(ctx.session, ctx.company_id, op["id"])
  if is_reminders:
    removed = [removal["invoice_id"] for removal in removals if removal["kind"] == REMINDER_BATCH_ITEM_KIND]
    items, taken_out = remaining_reminder_items(batch.items, removed), {"removed_invoice_ids": removed}
  else:
    items, taken_out = remaining_batch_items([zod_output(item) for item in batch.items], removals), {"removed": removals}
  view = {
    "id": op["id"],
    "status": op["status"],
    "created_at": op["created_at"],
    "batch_date": batch.batch_date,
    "items": [zod_output(item) for item in items],
    "excluded": [zod_output(excluded) for excluded in batch.excluded],
    **taken_out,
  }
  return JSONResponse({"data": to_js_value(view)})


@router.get("/pending-operations/{id}/items", summary="A daily batch as its review shows it", response_model=None)
@with_route_context("pending_operation.batch_items", uuid_params={"id": "VALIDATION_ERROR"})
async def read_batch_items(ctx: RouteContext, id: str) -> Response:
  op = await _daily_batch(ctx, id)
  return await _batch_view(ctx, op) if op else _refuse(ctx, "COLLECTION_BATCH_NOT_FOUND")


@router.patch("/pending-operations/{id}/items", summary="Take invoices out of a daily batch", response_model=None)
@with_route_context("pending_operation.narrow_items", require_admin=True, uuid_params={"id": "VALIDATION_ERROR"})
async def narrow_batch_items(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, NarrowBody, log=ctx.log, operation="pending_operation.narrow_items")
  except ValidationFailed as failed:
    return failed.response
  # The batch must belong to the active company before anything is written.
  op = await _daily_batch(ctx, id)
  if op is None:
    return _refuse(ctx, "COLLECTION_BATCH_NOT_FOUND")
  try:
    await remove_collection_batch_items(ctx.session, id, body.remove_invoice_ids)
  except BatchItemsRefused as refused:
    return _refuse(ctx, _NOT_FOUND_CODE[op["operation_type"]] if refused.code == "COLLECTION_BATCH_NOT_FOUND" else refused.code)
  return await _batch_view(ctx, op)


@router.get("/pending-operations/{id}/verifikat", summary="The verifikat approving a proposal would post", response_model=None)
@with_route_context("pending_operation.verifikat", uuid_params={"id": "VALIDATION_ERROR"})
async def read_approval_verifikat(ctx: RouteContext, id: str) -> Response:
  """Never cached: the answer follows the company's settings as they are now."""
  op = await repository.pending_operation(ctx.session, ctx.company_id, id)
  # Another company's proposal, or none, is not found; neither is one whose staged preview states its rows itself.
  if op is None or not verifikat_built_at_approval(op["operation_type"], op["params"]):
    return _refuse(ctx, "PENDING_OPERATION_NOT_FOUND")
  if op["status"] != "pending":
    return _refuse(ctx, "PENDING_OPERATION_NOT_PENDING")
  operation = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  answer = await approval_verifikat(operation, op["params"] or {})
  return JSONResponse({"data": to_js_value(answer)}, headers={"Cache-Control": "no-store"})
