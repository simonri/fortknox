"""The settings page's own routes (ports of src/app/api/settings/route.ts, settings/rot-rut-signal/route.ts and
settings/vacation-year-basis/route.ts, tenancy.api.02):

  GET  /settings                       the company_settings row (entity_type falls back to the company's)
  PUT  /settings                       the settings page's save (owner/admin), through api.companies.settings_service
  GET  /settings/rot-rut-signal        whether invoices carry ROT/RUT deductions (prompt for the payout deadline)
  GET  /settings/vacation-year-basis   whether the semesterår basis may change now, else the refusal code
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.agent import service as operations
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, zod_output
from api.companies import settings_service
from api.companies.router import router
from api.invoices import service as invoices
from api.vat import service as vat


def _value(value: Any) -> Any:
  """A column value as PostgREST's JSON carried it: numeric as a JSON number, dates and timestamps as ISO text."""
  if isinstance(value, Decimal):
    return float(value)
  if hasattr(value, "isoformat"):
    return value.isoformat()
  if type(value).__name__ == "UUID":
    return str(value)
  if isinstance(value, dict):
    return {k: _value(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_value(v) for v in value]
  return value


def _row(row: dict[str, Any]) -> dict[str, Any]:
  return {key: _value(value) for key, value in row.items()}


@router.get("/settings/rot-rut-signal", summary="Whether invoices carry ROT/RUT deductions", response_model=None)
@with_route_context("settings.rot_rut_signal")
async def rot_rut_signal(ctx: RouteContext) -> Response:
  count: int | None = None
  try:
    async with ctx.session.begin_nested():
      count = (
        await ctx.session.execute(text("SELECT count(*) FROM invoices WHERE company_id = :c AND deduction_total > 0"), {"c": ctx.company_id})
      ).scalar_one()
  except SQLAlchemyError as e:
    # Best-effort signal: hide the suggestion, but keep the failure observable.
    ctx.log.warning("rot-rut-signal: invoice count failed", code=getattr(getattr(e, "orig", None), "sqlstate", None))
  return JSONResponse({"data": {"has_rot_rut": count is not None and count > 0}})


@router.get("/settings", summary="The company settings", response_model=None)
@with_route_context("settings.get")
async def get_settings(ctx: RouteContext) -> Response:
  try:
    async with ctx.session.begin_nested():
      row = await settings_service.read_settings_row(ctx.session, ctx.company_id)
  except SQLAlchemyError as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)
  if row is None:
    # .single() on zero rows.
    return JSONResponse(
      {
        "error": get_error_message({"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object", "details": "The result contains 0 rows"})
      },
      status_code=500,
    )
  return JSONResponse({"data": _row(await settings_service.with_entity_type_fallback(ctx.session, ctx.company_id, row))})


def _settings_failure_response(outcome: settings_service.SettingsOutcome, ctx: RouteContext) -> Response:
  """The settings page reads `{error: '<Swedish sentence>'}` for a refused save and a failed write; only the role
  refusal, an unreadable role and the one refusal that is a question (BOOKKEEPING_LOCK_REOPENS_FILED_VAT: the page
  reads its code and the filed periods in details to ask the person) use the structured envelope."""
  if outcome.error is not None:
    return JSONResponse({"error": get_error_message(outcome.error)}, status_code=500)
  if outcome.code in ("FORBIDDEN", "INTERNAL_ERROR", "BOOKKEEPING_LOCK_REOPENS_FILED_VAT"):
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  entry = get_error_entry(outcome.code or "")
  message = outcome.message_sv or (entry.message_sv if entry is not None else None) or outcome.code
  pin = settings_service.PIN_ERRORS.get(outcome.code or "")
  status = entry.http_status if entry is not None else pin[0] if pin is not None else 400
  return JSONResponse({"error": message}, status_code=status)


class SettingsSaveSchema(UpdateSettingsSchema):
  """The settings page's save: the settings columns, plus the person's answer to BOOKKEEPING_LOCK_REOPENS_FILED_VAT
  (never a column; the API and MCP lock operation takes the same field)."""

  acknowledge_filed_vat_periods: ZBool = OMIT


@router.put("/settings", summary="Save the company settings", response_model=None)
@with_route_context("settings.update", require_admin=True)
async def update_settings(request: Request, ctx: RouteContext) -> Response:
  """Moving the lock date back over a filed momsperiod is refused here as on the API and MCP doors (409
  BOOKKEEPING_LOCK_REOPENS_FILED_VAT, the periods in details.filed_periods) until the save carries
  acknowledge_filed_vat_periods: the page shows the periods, the person confirms, and the save comes again."""
  try:
    body = await validate_body(request, SettingsSaveSchema)
  except ValidationFailed as failed:
    return failed.response
  changes = zod_output(body)
  acknowledged = changes.pop("acknowledge_filed_vat_periods", None)
  outcome = await settings_service.update_company_settings(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    ctx.log,
    changes,
    admin_verified=True,
    via="app",
    find_reopened_filed_vat_periods=vat.filed_vat_periods_reopened_by,
    refuse_reopening_filed_vat=acknowledged is not True,
  )
  if not outcome.ok:
    return _settings_failure_response(outcome, ctx)
  if outcome.dry_run:
    return JSONResponse({"data": _value(outcome.preview)})
  # Turning reminders off withdraws the pending reminder batch now: it can no longer be approved, so it must not wait
  # in Att göra for the reminder cron's next sweep. A failed withdrawal is logged, not a failed save.
  if outcome.data["reminders_turned_off"]:
    try:
      async with ctx.session.begin_nested():
        withdrawn = await invoices.withdraw_pending_reminder_batches(ctx.session, ctx.company_id, datetime.now(UTC))
      if withdrawn > 0:
        ctx.log.info("pending reminder batch withdrawn: reminders turned off")
    except PortStub:
      raise
    except Exception as e:
      ctx.log.error("failed to withdraw the pending reminder batch after reminders were turned off", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
  # The save registers the dimension codes already on journal lines when it turns dimensions on; the count lets the
  # toggle confirm it (None: not attempted, or the registration failed).
  return JSONResponse({"data": _row(outcome.data["settings"]), "dimension_codes_imported": outcome.data["dimension_codes_imported"]})


@router.get("/settings/vacation-year-basis", summary="Whether the vacation-year basis may change", response_model=None)
@with_route_context("settings.vacation_year_basis")
async def vacation_year_basis(ctx: RouteContext) -> Response:
  check = await settings_service.check_vacation_basis_change(ctx.session, ctx.company_id)
  if check.changeable:
    return JSONResponse({"data": {"changeable": True, "reason": None}})
  if check.code == "UNKNOWN_ERROR":
    return error_response(check.error, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"changeable": False, "reason": check.code}})
