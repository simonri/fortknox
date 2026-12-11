"""The byrå task routes (ports of src/app/api/byra/tasks/rules/**/route.ts and their wrapper,
src/lib/byra/tasks/route.ts, tenancy.api.05):

  POST          /byra/tasks/rules                        a recurring task for one client or several
  PATCH/DELETE  /byra/tasks/rules/{rule_id}              change or remove one
  PUT/DELETE    /byra/tasks/rules/{rule_id}/done/{date}  tick the day done, or take the tick back

The routes are team-scoped, not company-scoped: a task names its client company itself, and the byrå cockpit has no
active company. So they authenticate the user (requireAuth, MFA still enforced) instead of the company route context,
whose active-company resolution, tab guard and package doors belong to company-scoped writes. The caller must be a
member of a byrå team; the tables' policies (api.teams.tasks.write) decide which clients they reach.
"""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas._shared import Uuid
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_error import UNDEFINED, database_error_fields
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import safe_parse
from api.companies.http import RouteUser, require_auth
from api.logging import Logger
from api.postgres import DBSession
from api.teams.byra import get_byra_membership
from api.teams.endpoints import router
from api.teams.tasks.schemas import TaskRuleCreateSchema, TaskRuleUpdateSchema
from api.teams.tasks.write import TaskWriteResult, TaskWriteScope, create_task_rules, end_task_rule, set_task_done, update_task_rule

type Handler = Callable[[TaskWriteScope, str, Logger], Awaitable[Response]]


def _is_missing_table_error(error: BaseException) -> bool:
  """lib/bookkeeping/business-event-link.ts isMissingTableError: 42P01 or PostgREST's PGRST205."""
  fields = database_error_fields(error)
  return fields is not None and fields["code"] in ("42P01", "PGRST205")


async def _byra_task_route(operation: str, session: DBSession, route_user: Any, handler: Handler) -> Response:
  """byraTaskRoute: the signed-in member of a byrå team, the scope of their writes, and the error envelope."""
  log: Logger = structlog.get_logger(f"api/{operation}")
  request_id = f"req_{uuid4()}"
  try:
    user = await require_auth(session, route_user)
    if isinstance(user, Response):
      return user
    membership = await get_byra_membership(session, user.id)
    if membership is None:
      return error_response_from_code(
        "FORBIDDEN",
        log,
        request_id=request_id,
        message_sv="Uppgifter finns för byråns team.",
        message_en="Tasks are for an accounting firm's team.",
      )
    scope = TaskWriteScope(team_id=membership.team_id, user_id=str(user.id))
    return await handler(scope, request_id, log)
  except Exception as error:
    # The code shipped before its migration: the tables are not there yet.
    if _is_missing_table_error(error):
      return error_response_from_code(
        "TRANSIENT_ERROR",
        log,
        request_id=request_id,
        reason="byra task tables missing",
        message_sv="Uppgifterna är inte på plats ännu. Försök igen om en stund.",
        message_en="Tasks are not available yet. Try again in a moment.",
      )
    return error_response(error, log, request_id=request_id)


def task_write_response(result: TaskWriteResult, log: Logger, request_id: str, status: int = 200) -> Response:
  """A write's answer: its data with `status`, or the refusal in the error envelope."""
  if result["ok"]:
    return JSONResponse({"data": result["preview"] if result.get("dry_run") else result["data"]}, status_code=status)
  return error_response_from_code(
    result["code"],
    log,
    request_id=request_id,
    message_sv=result["message_sv"],
    message_en=result["message_en"],
    details=result.get("details", UNDEFINED),
  )


@router.post("/byra/tasks/rules", summary="Create a recurring byrå task for one or more clients", response_model=None)
async def create_byra_task_rules(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """A recurring task for one client company or several at once (one rule per client), from Uppgifter in the byrå
  cockpit. Body `{company_ids, title, note?, cadence: 'weekly' | 'monthly', weekday (1 = Monday) | month_day,
  assignee_user_id}`. The owner must be a member of the byrå team who reaches every chosen client. Answers 201
  `{data: {rules}}`; the rules start today."""

  async def handler(scope: TaskWriteScope, request_id: str, log: Logger) -> Response:
    try:
      body = await validate_body(request, TaskRuleCreateSchema)
    except ValidationFailed as failed:
      return failed.response
    return task_write_response(await create_task_rules(route_session, scope, body.parsed()), log, request_id, 201)

  return await _byra_task_route("byra.tasks.rules.create", route_session, route_user, handler)


@router.patch("/byra/tasks/rules/{rule_id}", summary="Change a recurring byrå task", response_model=None)
async def update_byra_task_rule(rule_id: str, request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """Change a recurring task's title, note, owner or schedule. Body: any of `{title, note, assignee_user_id, cadence
  with weekday or month_day}`. Another schedule ends this rule today and starts a new one today, so earlier weeks keep
  their days and ticks: the answer `{data: {rule, replaced_rule_id}}` then names the new rule and the one it replaced.
  404 for a rule the caller does not reach, 409 for a removed one."""

  async def handler(scope: TaskWriteScope, request_id: str, log: Logger) -> Response:
    if not safe_parse(Uuid, rule_id).success:
      return error_response_from_code("NOT_FOUND", log, request_id=request_id)
    try:
      body = await validate_body(request, TaskRuleUpdateSchema)
    except ValidationFailed as failed:
      return failed.response
    return task_write_response(await update_task_rule(route_session, scope, rule_id, body.parsed()), log, request_id)

  return await _byra_task_route("byra.tasks.rules.update", route_session, route_user, handler)


@router.delete("/byra/tasks/rules/{rule_id}", summary="Remove a recurring byrå task", response_model=None)
async def end_byra_task_rule(rule_id: str, route_session: DBSession, route_user: RouteUser) -> Response:
  """Remove a recurring task. Its rule ends today: it no longer falls due, and the weeks before keep it with their
  ticks. Answers `{data: {rule}}`; removing it again changes nothing."""

  async def handler(scope: TaskWriteScope, request_id: str, log: Logger) -> Response:
    if not safe_parse(Uuid, rule_id).success:
      return error_response_from_code("NOT_FOUND", log, request_id=request_id)
    return task_write_response(await end_task_rule(route_session, scope, rule_id, today_iso_stockholm()), log, request_id)

  return await _byra_task_route("byra.tasks.rules.end", route_session, route_user, handler)


def _path_task_refusal(rule_id: str, date: str, log: Logger, request_id: str) -> Response | None:
  """The answer for a path that names no task, or None."""
  if not safe_parse(Uuid, rule_id).success:
    return error_response_from_code("NOT_FOUND", log, request_id=request_id)
  if not is_sane_date_string(date):
    return error_response_from_code(
      "VALIDATION_ERROR",
      log,
      request_id=request_id,
      message_sv="Datumet ska skrivas ÅÅÅÅ-MM-DD.",
      message_en="The date is written YYYY-MM-DD.",
    )
  return None


@router.put("/byra/tasks/rules/{rule_id}/done/{date}", summary="Tick a byrå task done for a due date", response_model=None)
async def set_byra_task_done(rule_id: str, date: str, route_session: DBSession, route_user: RouteUser) -> Response:
  """Tick the task of that due date done. The tick records the caller and the time; ticking a day already done keeps
  the first tick. Answers `{data: {done: {rule_id, occurrence_date, done_by, done_at}}}`. 400 for a day the task does
  not fall due on, 404 for a rule the caller does not reach."""

  async def handler(scope: TaskWriteScope, request_id: str, log: Logger) -> Response:
    refusal = _path_task_refusal(rule_id, date, log, request_id)
    if refusal is not None:
      return refusal
    return task_write_response(await set_task_done(route_session, scope, rule_id, date, True), log, request_id)

  return await _byra_task_route("byra.tasks.done.set", route_session, route_user, handler)


@router.delete("/byra/tasks/rules/{rule_id}/done/{date}", summary="Take back a byrå task's tick for a due date", response_model=None)
async def clear_byra_task_done(rule_id: str, date: str, route_session: DBSession, route_user: RouteUser) -> Response:
  """Take the tick back, whoever made it. Answers `{data: {done: null}}`, also when the day was not ticked."""

  async def handler(scope: TaskWriteScope, request_id: str, log: Logger) -> Response:
    refusal = _path_task_refusal(rule_id, date, log, request_id)
    if refusal is not None:
      return refusal
    return task_write_response(await set_task_done(route_session, scope, rule_id, date, False), log, request_id)

  return await _byra_task_route("byra.tasks.done.clear", route_session, route_user, handler)
