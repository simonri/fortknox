"""The company's deadlines (port of src/app/api/deadlines/** and src/app/api/tax-deadlines/generate/route.ts)."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.accounts.ops import attempt
from api.agent.service import session_failure_response
from api.bookkeeping.rows import pg_row
from api.common.api_schemas._shared import IsoDate, TimeString, Uuid
from api.common.api_schemas.enums import DeadlinePrioritySchema, DeadlineSourceSchema, DeadlineTypeSchema, TaxDeadlineTypeSchema
from api.common.api_schemas.periods import CreateDeadlineSchema
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZodModel, ZString, js_trim, min_len, zod_output
from api.deadlines.completion import set_deadline_completion
from api.deadlines.removal import remove_deadline
from api.deadlines.rows import DEADLINE_WITH_CUSTOMER_SQL, deadline_with_customer, read_deadline, read_deadline_page
from api.invoices import insert_row
from api.tax import deadline_generator

router = APIRouter(tags=["deadlines"])

DEADLINE_ID_PARAMS = {"deadline_id": "DEADLINE_NOT_FOUND"}


class UpdateDeadlineSchema(ZodModel):
  """CreateDeadlineSchema.partial()."""

  title: Annotated[ZString, min_len(1, "Title is required")] = OMIT
  due_date: IsoDate = OMIT
  due_time: TimeString | None = None
  deadline_type: DeadlineTypeSchema = OMIT
  priority: DeadlinePrioritySchema | None = None
  customer_id: Uuid | None = None
  notes: ZString | None = None
  tax_deadline_type: TaxDeadlineTypeSchema | None = None
  tax_period: ZString | None = None
  source: DeadlineSourceSchema = OMIT
  linked_report_type: ZString | None = None
  linked_report_period: dict[ZString, Any] | None = None


class CompleteDeadlineSchema(ZodModel):
  """Strict: `is_completed` must be a genuine boolean or absent. A parser that degraded {"is_completed": "false"} to a
  toggle was the exact hazard the explicit-state contract removes, since a truthy-string undo could re-complete the row it
  meant to un-tick. Wrong types are a 400, never a guess."""

  model_config = ConfigDict(extra="forbid")

  is_completed: ZBool = OMIT


def _database_failure(error: Any) -> Response:
  return JSONResponse({"error": get_error_message(error)}, status_code=500)


def _not_found() -> Response:
  return JSONResponse({"error": "Deadline not found"}, status_code=404)


async def _write(ctx: RouteContext, write: Callable[[], Awaitable[str | None]]) -> Response:
  """`.select('*, customer:customers(id, name)').single()` after a write, which answers the written row's id."""
  try:
    async with ctx.session.begin_nested():
      deadline_id = await write()
  except DBAPIError as error:
    return _database_failure(error)
  if deadline_id is None:
    return _not_found()
  return await _deadline_response(ctx, deadline_id)


async def _deadline_response(ctx: RouteContext, deadline_id: str) -> Response:
  result = await read_deadline(ctx.session, ctx.company_id, deadline_id)
  if result.error is not None:
    return _database_failure(result.error)
  if result.first is None:
    return _not_found()
  return JSONResponse({"data": deadline_with_customer(result.first)})


@router.get("/deadlines", summary="List deadlines", response_model=None)
@with_route_context("deadline.list")
async def list_deadlines(request: Request, ctx: RouteContext) -> Response:
  """Query params: `status` ('all', the default, 'pending' or 'completed'), `type` (a deadline type), `from` and `to`
  (ISO dates). Dismissed system deadlines are an explicit opt-out and never listed."""

  def param(name: str) -> str | None:
    return next(iter(request.query_params.getlist(name)), None)

  conditions = ["d.dismissed_at IS NULL"]
  params = {"company_id": str(ctx.company_id)}
  status = param("status")
  if status in ("pending", "completed"):
    conditions.append(f"d.is_completed = {'true' if status == 'completed' else 'false'}")
  for name, condition in (
    ("type", "d.deadline_type = :type"),
    ("from", "d.due_date >= CAST(CAST(:from AS text) AS date)"),
    ("to", "d.due_date <= CAST(CAST(:to AS text) AS date)"),
  ):
    if value := param(name):
      conditions.append(condition)
      params[name] = value

  result = await attempt(ctx.session, f"{DEADLINE_WITH_CUSTOMER_SQL} AND {' AND '.join(conditions)} ORDER BY d.due_date", params)
  if result.error is not None:
    return _database_failure(result.error)
  return JSONResponse({"data": [deadline_with_customer(row) for row in result.rows]})


@router.post("/deadlines", summary="Create a deadline", response_model=None)
@with_route_context("deadline.create", require_write=True)
async def create_deadline(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CreateDeadlineSchema)
  except ValidationFailed as failed:
    return failed.response

  async def insert() -> str:
    row = await insert_row.insert_returning(
      ctx.session,
      "deadlines",
      {
        "user_id": ctx.user.id,
        "company_id": ctx.company_id,
        "title": body.title,
        "due_date": body.due_date,
        "due_time": body.due_time or None,
        "deadline_type": body.deadline_type,
        "priority": body.priority or "normal",
        "customer_id": body.customer_id or None,
        "notes": body.notes or None,
      },
    )
    return row["id"]

  return await _write(ctx, insert)


@router.get("/deadlines/page", summary="The deadlines and overdue invoices of the Viktiga datum page", response_model=None)
@with_route_context("deadline.page")
async def read_page(ctx: RouteContext) -> Response:
  """Fortknox-only: the page's supabase-js reads. `{data: {deadlines: [deadline + {customer: {name} | null,
  source_document: {file_name} | null}], overdue_invoices: [{due_date, total, total_sek, remaining_amount, currency}]}}`,
  the deadlines by due date. Either read failing fails both, as the page's Promise.all did."""
  deadlines, invoices = await read_deadline_page(ctx.session, ctx.company_id, today_iso_stockholm())
  if error := deadlines.error or invoices.error:
    return _database_failure(error)
  return JSONResponse({"data": {"deadlines": [pg_row(row) for row in deadlines.rows], "overdue_invoices": [pg_row(row) for row in invoices.rows]}})


@router.get("/deadlines/{deadline_id}", summary="Get a deadline", response_model=None)
@with_route_context("deadline.get", uuid_params=DEADLINE_ID_PARAMS)
async def get_deadline(ctx: RouteContext, deadline_id: str) -> Response:
  return await _deadline_response(ctx, deadline_id)


_UPDATABLE = ("title", "due_date", "due_time", "deadline_type", "priority", "customer_id", "notes")


@router.put("/deadlines/{deadline_id}", summary="Update a deadline", response_model=None)
@with_route_context("deadline.update", require_write=True, uuid_params=DEADLINE_ID_PARAMS)
async def update_deadline(request: Request, ctx: RouteContext, deadline_id: str) -> Response:
  """Sparse: a field the body does not carry keeps its value."""
  try:
    body = zod_output(await validate_body(request, UpdateDeadlineSchema, log=ctx.log, operation="deadline.update"))
  except ValidationFailed as failed:
    return failed.response
  values = {field: body[field] for field in _UPDATABLE if field in body}
  if not values:
    return JSONResponse({"error": "Nothing to update"}, status_code=400)

  async def update() -> str | None:
    rows = await insert_row.update_returning(ctx.session, "deadlines", values, {"id": deadline_id, "company_id": ctx.company_id}, returning="id")
    return rows[0]["id"] if rows else None

  return await _write(ctx, update)


@router.delete("/deadlines/{deadline_id}", summary="Delete a deadline, or dismiss a generated one", response_model=None)
@with_route_context("deadline.delete", require_write=True, uuid_params=DEADLINE_ID_PARAMS)
async def delete_deadline(ctx: RouteContext, deadline_id: str) -> Response:
  """The rule (a system row is dismissed, never deleted, so the nightly repair does not recreate it) is
  api.deadlines.removal, shared with gnubok_delete_deadline."""
  outcome = await remove_deadline(ctx.session, ctx.company_id, deadline_id, dry_run=False)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"success": True, "dismissed": True} if outcome.data["effect"] == "dismissed" else {"success": True})


@router.post("/deadlines/{deadline_id}/complete", summary="Set a deadline's completion", response_model=None)
@with_route_context("deadline.toggle_complete", require_write=True)
async def complete_deadline(request: Request, ctx: RouteContext, deadline_id: str) -> Response:
  """The body is optional. When it carries a boolean `is_completed` the route sets exactly that state; no body (or `{}`)
  toggles. A body that is present but malformed (wrong type, unknown keys, broken JSON) is a 400, never reinterpreted.

  Honouring an explicit state is what makes "Ångra" an undo rather than a second toggle: the row can already have been
  un-ticked in another tab or by an MCP agent between the toast appearing and the click landing, and a blind toggle would
  then re-complete a Skatteverket deadline the user was trying to put back on the list. An explicit state the deadline
  already has writes nothing, so completed_at keeps the moment it was first ticked off."""
  is_completed: bool | None = None
  if js_trim((await request.body()).decode("utf-8", "replace")):
    try:
      is_completed = zod_output(await validate_body(request, CompleteDeadlineSchema)).get("is_completed")
    except ValidationFailed as failed:
      return failed.response

  # The rule (which deadline, which state, what is written) is api.deadlines.completion, shared with
  # gnubok_complete_deadline.
  outcome = await set_deadline_completion(ctx.session, ctx.company_id, deadline_id, is_completed=is_completed, dry_run=False)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": outcome.data.deadline})


@router.post("/tax-deadlines/generate", summary="Generate the company's tax deadlines", response_model=None)
@with_route_context("tax_deadlines.generate", require_write=True)
async def generate_tax_deadlines(ctx: RouteContext) -> Response:
  settings = (await deadline_generator.read_deadline_settings(ctx.session, ctx.company_id)).first
  if settings is None:
    return JSONResponse({"error": "Company settings not found"}, status_code=404)
  try:
    async with ctx.session.begin_nested():
      result = await deadline_generator.regenerate_tax_deadlines_for_user(ctx.session, ctx.company_id, deadline_generator.to_deadline_settings(settings))
  except Exception as error:
    ctx.log.error("tax deadline generation failed", error=repr(error))  # noqa: TRY400 - the TS log.error
    return JSONResponse({"error": "Failed to generate tax deadlines"}, status_code=500)
  return JSONResponse({"success": True, "created": result["created"], "deleted": result["deleted"]})
