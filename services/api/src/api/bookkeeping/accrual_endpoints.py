"""The accrual-schedule routes (ports of src/app/api/bookkeeping/accruals/**/route.ts, bookkeeping.api.01): the
periodiseringar list, "Bokför förfallna" and "Lös upp nu". The daily post-due cron is the bookkeeping.accruals_post_due
actor (api.bookkeeping.jobs)."""

from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping import accruals_service
from api.bookkeeping.accruals_compute import first_of_month
from api.bookkeeping.accruals_errors import (
  ACCRUAL_NOTHING_TO_DISSOLVE,
  ACCRUAL_SCHEDULE_NOT_ACTIVE,
  ACCRUAL_SCHEDULE_NOT_FOUND,
  AccrualScheduleNotActiveError,
  is_accrual_error,
)
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_utc
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import ZodModel


class ListQuerySchema(ZodModel):
  status: Literal["active", "completed", "cancelled", "all"] = "active"


@router.get("/bookkeeping/accruals", summary="Accrual schedules with their installments", response_model=None)
@with_route_context("accruals.list")
async def list_accruals(request: Request, ctx: RouteContext) -> Response:
  """Schedules with their installments for the periodiseringar page, plus a `due_count` of pending installments whose
  month has begun (drives the "Bokför förfallna" banner)."""
  try:
    query = validate_query(request.query_params, ListQuerySchema, log=ctx.log, operation="accruals.list")
  except ValidationFailed as e:
    return e.response
  status = query.status

  try:
    async with ctx.session.begin_nested():
      schedules = [
        pg_row(r)
        for r in (
          await ctx.session.execute(
            text("SELECT * FROM accrual_schedules WHERE company_id = :c" + ("" if status == "all" else " AND status = :s") + " ORDER BY created_at DESC"),
            {"c": ctx.company_id, **({} if status == "all" else {"s": status})},
          )
        )
        .mappings()
        .all()
      ]
      installment_rows = (
        (
          await ctx.session.execute(
            text("SELECT * FROM accrual_schedule_installments WHERE schedule_id = ANY(:ids)"),
            {"ids": [s["id"] for s in schedules]},
          )
        )
        .mappings()
        .all()
        if schedules
        else []
      )
  except DBAPIError as e:
    ctx.log.error("failed to list accrual schedules", error=repr(e))  # noqa: TRY400 - the TS log.error
    return error_response(e, ctx.log, request_id=ctx.request_id)

  by_schedule: dict[str, list[dict[str, object]]] = {}
  for row in installment_rows:
    installment = pg_row(row)
    by_schedule.setdefault(installment["schedule_id"], []).append(installment)

  today_month = first_of_month(today_iso_utc())
  due_count = 0
  data = []
  for schedule in schedules:
    installments = sorted(by_schedule.get(schedule["id"], []), key=lambda i: str(i["period_month"]))
    if schedule["status"] == "active":
      due_count += sum(1 for i in installments if i["status"] == "pending" and str(i["period_month"]) <= today_month)
    data.append({**schedule, "installments": installments})

  return JSONResponse({"data": data, "due_count": due_count})


@router.post("/bookkeeping/accruals/post-due", summary="Post the due accrual installments now", response_model=None)
@with_route_context("accruals.post_due", require_write=True)
async def post_due(ctx: RouteContext) -> Response:
  """Manual "Bokför förfallna periodiseringar" for the active company: complements the daily cron (same service, so a
  click during the cron's run posts nothing twice), so nobody waits for the nightly run after creating a schedule with
  elapsed months or after fixing a blocked installment."""
  result = await accruals_service.post_due_installments(ctx.session, ctx.company_id, user_id=ctx.user.id)
  return JSONResponse({"data": accruals_service.post_due_result_json(result)})


@router.post("/bookkeeping/accruals/{schedule_id}/dissolve", summary="Dissolve what remains on a schedule now", response_model=None)
@with_route_context("accruals.dissolve", require_write=True)
async def dissolve(ctx: RouteContext, schedule_id: str) -> Response:
  """ "Lös upp nu": books the schedule's remaining months in ONE verifikat dated today (clamped by lock date) and
  completes the schedule. Cancelling-with-storno only happens via the credit flows."""
  try:
    result = await accruals_service.dissolve_schedule_now(ctx.session, ctx.company_id, ctx.user.id, schedule_id)
    # Manual financial write: log the acting user for auditability.
    ctx.log.info(
      "accrual schedule dissolved",
      userId=str(ctx.user.id),
      companyId=str(ctx.company_id),
      scheduleId=schedule_id,
      amount=float(result.amount),
      journalEntryId=result.journal_entry_id,
    )
    return JSONResponse({"data": {"journalEntryId": result.journal_entry_id, "amount": float(result.amount)}})
  except Exception as err:
    # Typed domain errors carry a stable code: never match Swedish prose.
    if is_accrual_error(err):
      match getattr(err, "code", None):
        case code if code == ACCRUAL_SCHEDULE_NOT_FOUND:
          return error_response_from_code("ACCRUAL_NOT_FOUND", ctx.log, request_id=ctx.request_id)
        case code if code == ACCRUAL_SCHEDULE_NOT_ACTIVE:
          assert isinstance(err, AccrualScheduleNotActiveError)
          return error_response_from_code("ACCRUAL_NOT_ACTIVE", ctx.log, request_id=ctx.request_id, details={"currentStatus": err.current_status})
        case code if code == ACCRUAL_NOTHING_TO_DISSOLVE:
          return error_response_from_code("ACCRUAL_NOTHING_TO_DISSOLVE", ctx.log, request_id=ctx.request_id)
    ctx.log.error("accrual dissolve failed", error=repr(err), entityId=schedule_id)  # noqa: TRY400 - the TS log.error
    return error_response_from_code("ACCRUAL_DISSOLVE_FAILED", ctx.log, request_id=ctx.request_id, details={"reason": get_error_message(err)})
