"""The accrual-schedule routes (ports of src/app/api/bookkeeping/accruals/**/route.ts, bookkeeping.api.01): the
periodiseringar list, "Ny periodisering", "Bokför förfallna" and "Lös upp nu". The daily post-due cron is the bookkeeping.accruals_post_due
actor (api.bookkeeping.jobs)."""

from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import accruals_service
from api.bookkeeping.accruals_errors import (
  ACCRUAL_NOTHING_TO_DISSOLVE,
  ACCRUAL_SCHEDULE_NOT_ACTIVE,
  ACCRUAL_SCHEDULE_NOT_FOUND,
  AccrualScheduleNotActiveError,
  is_accrual_error,
)
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, ZString, uuid, zod_output, zod_refine


class ListQuerySchema(ZodModel):
  status: Literal["active", "completed", "cancelled", "all"] = "active"
  # The schedules of one invoice, for its page's "Ändra periodisering".
  supplier_invoice_id: Annotated[ZString, uuid()] = OMIT
  invoice_id: Annotated[ZString, uuid()] = OMIT


@router.get("/bookkeeping/accruals", summary="Accrual schedules with their installments", response_model=None)
@with_route_context("accruals.list")
async def list_accruals(request: Request, ctx: RouteContext) -> Response:
  """GET ?status=active|completed|cancelled|all[&supplier_invoice_id=...|&invoice_id=...]: schedules with their
  installments for the periodiseringar page and the invoice pages, plus a `due_count` of pending installments whose
  day has come (drives the "Bokför förfallna" banner), by the same rule the posting run books by
  (installment_due_date)."""
  try:
    query = validate_query(request.query_params, ListQuerySchema, log=ctx.log, operation="accruals.list")
  except ValidationFailed as e:
    return e.response
  status = query.status
  filters = ""
  params: dict[str, object] = {"c": ctx.company_id}
  if status != "all":
    filters += " AND status = :s"
    params["s"] = status
  if query.supplier_invoice_id:
    filters += " AND supplier_invoice_id = CAST(:si AS uuid)"
    params["si"] = query.supplier_invoice_id
  if query.invoice_id:
    filters += " AND invoice_id = CAST(:ii AS uuid)"
    params["ii"] = query.invoice_id

  try:
    async with ctx.session.begin_nested():
      schedules = [
        pg_row(r)
        for r in (
          await ctx.session.execute(
            text("SELECT * FROM accrual_schedules WHERE company_id = :c" + filters + " ORDER BY created_at DESC"),
            params,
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

  today = today_iso_stockholm()
  due_count = 0
  data = []
  for schedule in schedules:
    installments = sorted(by_schedule.get(schedule["id"], []), key=lambda i: str(i["period_month"]))
    if schedule["status"] == "active":
      due_count += sum(
        1 for i in installments if i["status"] == "pending" and accruals_service.installment_due_date(schedule, str(i["period_month"])) <= today
      )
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


class CreateBodySchema(operations.CreateManualAccrualFields):
  dry_run: ZBool = OMIT

  @zod_refine
  def _names_period(self) -> "CreateBodySchema":
    ctx = RefineCtx()
    if not operations.create_names_period(self):
      ctx.add(operations.CREATE_NEEDS_A_PERIOD["message"], operations.CREATE_NEEDS_A_PERIOD["path"])
    ctx.done()
    return self


@router.post("/bookkeeping/accruals", summary="Create a periodisering by hand (Ny periodisering)", status_code=201, response_model=None)
@with_route_context("accruals.create", require_write=True)
async def create_accrual(request: Request, ctx: RouteContext) -> Response:
  """ "Ny periodisering": a periodisering set up by hand from a posted verifikat or the ingående balans.
  { dry_run: true } answers the months and what remains to spread, and writes nothing; the dialog shows it before the
  user confirms. The rules live in createManualAccrualSchedule, the same service the v1 endpoint and
  gnubok_create_accrual_schedule run (operation accrual-schedules.create)."""
  try:
    body = await validate_body(request, CreateBodySchema)
  except ValidationFailed as e:
    return e.response
  input_ = zod_output(body)
  dry_run = input_.pop("dry_run", None) is True
  outcome = await operations.ACCRUAL_SCHEDULES_CREATE.run(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log), input_, dry_run=dry_run
  )
  if not _field(outcome, "ok"):
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if _field(outcome, "dryRun", "dry_run"):
    return JSONResponse({"data": _field(outcome, "preview")})
  data = _field(outcome, "data")
  ctx.log.info("manual accrual schedule created", userId=str(ctx.user.id), companyId=str(ctx.company_id), scheduleId=data.get("accrual_schedule_id"))
  return JSONResponse({"data": data}, status_code=201)


def _field(outcome: Any, *names: str) -> Any:
  """An operation outcome's field, read off a mapping (the TS shape) or an outcome object."""
  for name in names:
    value = outcome.get(name) if isinstance(outcome, dict) else getattr(outcome, name, None)
    if value is not None:
      return value
  return None
