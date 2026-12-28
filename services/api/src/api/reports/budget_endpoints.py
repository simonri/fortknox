# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The dashboard's budget doors (ports of src/app/api/budgets/** and src/lib/budgets/session.ts), over budget_service:

GET, POST /budgets                         ?fiscal_period_id, ?include_archived
PATCH, DELETE /budgets/{id}
GET /budgets/{id}/grid                     ?mode, ?dim_no with ?dim_code
POST /budgets/{id}/lines
POST /budgets/{id}/spread, /copy-actuals   ?dry_run=true answers the preview and writes nothing
POST /budgets/{id}/import, /import/preview multipart: file, sign, replace. Two routes rather than a flag: a door's permission is
                                           decided by its path, and the preview only reads
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.invariants.uuid import is_uuid
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import ZodModel, ZodValidationError, parse
from api.reports import budget_service
from api.reports.budget_schemas import (
  BudgetGridInput,
  CopyActualsInput,
  CreateBudgetInput,
  ImportBudgetOptions,
  ListBudgetsInput,
  SpreadInput,
  UpdateBudgetInput,
  UpsertBudgetLinesInput,
)
from api.reports.endpoints import refused, router, search_param
from api.sie import budget_import

__all__ = ["router"]


@dataclass(frozen=True, slots=True)
class WithBudgetId:
  """withBudgetId: the operation's schema with `budget_id` filled in from the route path."""

  budget_id: str
  schema: type[ZodModel]

  def zod_parse(self, raw: Any) -> Any:
    return parse(self.schema, {**raw, "budget_id": self.budget_id} if isinstance(raw, Mapping) else raw)


def _operation(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(ctx: RouteContext, outcome: OperationOutcome, status_code: int = 200) -> Response:
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": to_js_value(outcome.preview if outcome.dry_run else outcome.data)}, status_code=status_code)


def _is_dry_run(request: Request) -> bool:
  return search_param(request, "dry_run") == "true"


@router.get("/budgets", summary="The budgets of the company, or of one fiscal year", response_model=None)
@with_route_context("budgets.list")
async def list_budgets(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, ListBudgetsInput)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.list_budgets(_operation(ctx), query))


@router.post("/budgets", summary="Create a named budget", response_model=None)
@with_route_context("budgets.create", require_write=True)
async def create_budget(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CreateBudgetInput)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.create_budget(_operation(ctx), body), 201)


@router.patch("/budgets/{id}", summary="Rename, make default, archive or restore a budget", response_model=None)
@with_route_context("budgets.update", require_write=True)
async def update_budget(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, WithBudgetId(id, UpdateBudgetInput))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.update_budget(_operation(ctx), body))


@router.delete("/budgets/{id}", summary="Delete a budget and its amounts", response_model=None)
@with_route_context("budgets.delete", require_write=True)
async def delete_budget(ctx: RouteContext, id: str) -> Response:
  if not is_uuid(id):
    return refused(ctx, "BUDGET_NOT_FOUND")
  return _answer(ctx, await budget_service.delete_budget(_operation(ctx), id))


@router.get("/budgets/{id}/grid", summary="A budget as an account by month grid", response_model=None)
@with_route_context("budgets.grid")
async def get_budget_grid(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    query = validate_query(request.query_params, WithBudgetId(id, BudgetGridInput))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.budget_grid(_operation(ctx), query))


@router.post("/budgets/{id}/lines", summary="Save the grid's changed cells, all or none", response_model=None)
@with_route_context("budgets.lines.upsert", require_write=True)
async def save_budget_lines(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, WithBudgetId(id, UpsertBudgetLinesInput))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.save_budget_lines(_operation(ctx), body))


@router.post("/budgets/{id}/spread", summary="Spread an account's yearly amount over the months", response_model=None)
@with_route_context("budgets.spread", require_write=True)
async def spread_budget(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, WithBudgetId(id, SpreadInput))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.spread_budget(_operation(ctx), body, dry_run=_is_dry_run(request)))


@router.post("/budgets/{id}/copy-actuals", summary="Copy a year's booked result into the budget", response_model=None)
@with_route_context("budgets.copy_actuals", require_write=True)
async def copy_actuals(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, WithBudgetId(id, CopyActualsInput))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await budget_service.copy_actuals_to_budget(_operation(ctx), body, dry_run=_is_dry_run(request)))


@router.post("/budgets/{id}/import/preview", summary="Preview a budget file import", response_model=None)
@with_route_context("budgets.import.preview")
async def preview_budget_import(request: Request, ctx: RouteContext, id: str) -> Response:
  return await _import(request, ctx, id, dry_run=True)


@router.post("/budgets/{id}/import", summary="Import a budget file", response_model=None)
@with_route_context("budgets.import", require_write=True)
async def import_budget(request: Request, ctx: RouteContext, id: str) -> Response:
  return await _import(request, ctx, id, dry_run=False)


async def _import(request: Request, ctx: RouteContext, budget_id: str, *, dry_run: bool) -> Response:
  """budgetImportDoor (src/lib/import/budget/session-door.ts): one multipart reader, so the preview the user confirms and the
  import it confirms read the file and its options the same way."""
  if not is_uuid(budget_id):
    return refused(ctx, "BUDGET_NOT_FOUND")
  if not request.headers.get("content-type", "").startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
    ctx.log.warning("budget import body is not multipart form data")
    return refused(ctx, "BUDGET_IMPORT_UNREADABLE")
  try:
    form = await request.form()
  except HTTPException as error:
    ctx.log.warning("budget import body is not multipart form data", error=error.detail)
    return refused(ctx, "BUDGET_IMPORT_UNREADABLE")
  file = form.get("file")
  if not isinstance(file, UploadFile):
    return _validation_error("file is required")
  replace = form.get("replace")
  given = {"sign": form.get("sign") or None, "replace": None if replace is None else replace == "true"}
  try:
    options = parse(ImportBudgetOptions, {key: value for key, value in given.items() if value is not None})
  except ZodValidationError:
    return _validation_error("sign must be debit_positive or revenue_positive")
  outcome = await budget_import.import_budget_file(
    _operation(ctx),
    budget_id=budget_id,
    filename=file.filename or "",
    content=await file.read(),
    sign=options.sign,
    replace=options.replace,
    dry_run=dry_run,
  )
  return _answer(ctx, outcome)


def _validation_error(message: str) -> JSONResponse:
  return JSONResponse({"error": message, "type": "validation_error"}, status_code=400)
