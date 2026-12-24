"""Slutskattebesked and omprövningsbeslut whose kvarskatt gets a deadline (port of
src/app/api/tax-assessment-notices/**)."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.common.api_schemas.enums import CreateTaxAssessmentNoticeSchema, UpdateTaxAssessmentNoticeSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.tax import deadline_generator

router = APIRouter(tags=["tax"])

_NO_ROWS = {"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}
"""PostgREST's answer to `.single()` with zero rows."""

_NOTICE_SQL = """
  SELECT n.*, p.id AS _period_id, p.name AS _period_name, p.period_start AS _period_start, p.period_end AS _period_end
    FROM tax_assessment_notices n LEFT JOIN fiscal_periods p ON p.id = n.fiscal_period_id
   WHERE n.company_id = CAST(CAST(:c AS text) AS uuid)"""


def _notice(row: Any) -> dict[str, Any]:
  """`*, fiscal_period:fiscal_periods(id, name, period_start, period_end)`."""
  values = pg_row(row)
  period = {"id": values.pop("_period_id"), "name": values.pop("_period_name")}
  period |= {"period_start": values.pop("_period_start"), "period_end": values.pop("_period_end")}
  return {**values, "fiscal_period": None if period["id"] is None else period}


async def _read_notice(session: AsyncSession, company_id: UUID, notice_id: str) -> DbResult:
  return await attempt(session, f"{_NOTICE_SQL} AND n.id = CAST(CAST(:id AS text) AS uuid)", {"c": str(company_id), "id": notice_id})


async def _read_fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> DbResult:
  return await attempt(
    session,
    "SELECT id, name FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
    {"id": fiscal_period_id, "c": str(company_id)},
  )


def _internal_error(ctx: RouteContext, message: str, error: Any) -> Response:
  ctx.log.error(message, error=repr(error))
  return error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id, details={"reason": get_error_message(error)})


def _kvarskatt_title(decision_type: str, period_name: str) -> str:
  return f"Kvarskatt {'omprövning' if decision_type == 'reassessment' else 'slutskattebesked'}, {period_name}"


async def _regenerate(ctx: RouteContext) -> Response | None:
  """The company's deadlines follow the notice; an answer only when its settings cannot be read."""
  settings = await deadline_generator.read_deadline_settings(ctx.session, ctx.company_id)
  if settings.first is None:
    return _internal_error(ctx, "deadline settings lookup failed", settings.error or _NO_ROWS)
  await deadline_generator.regenerate_tax_deadlines_for_user(ctx.session, ctx.company_id, deadline_generator.to_deadline_settings(settings.first))
  return None


@router.get("/tax-assessment-notices", summary="List tax assessment notices", response_model=None)
@with_route_context("tax-assessment-notice.list")
async def list_notices(ctx: RouteContext) -> Response:
  result = await attempt(ctx.session, f"{_NOTICE_SQL} AND n.archived_at IS NULL ORDER BY n.payment_due_date", {"c": str(ctx.company_id)})
  if result.error is not None:
    return _internal_error(ctx, "tax assessment notice list failed", result.error)
  return JSONResponse({"data": [_notice(row) for row in result.rows]})


@router.post("/tax-assessment-notices", summary="Record a tax assessment notice", response_model=None)
@with_route_context("tax-assessment-notice.create", require_write=True)
async def create_notice(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CreateTaxAssessmentNoticeSchema, log=ctx.log, operation="tax-assessment-notice.create")
  except ValidationFailed as failed:
    return failed.response

  fiscal_period = await _read_fiscal_period(ctx.session, ctx.company_id, body.fiscal_period_id)
  if fiscal_period.error is not None:
    return _internal_error(ctx, "fiscal period lookup failed", fiscal_period.error)
  if fiscal_period.first is None:
    return error_response_from_code("FISCAL_PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  saved = await attempt(
    ctx.session,
    """
      INSERT INTO tax_assessment_notices (company_id, user_id, fiscal_period_id, decision_type, decision_date, payment_due_date, archived_at)
      VALUES (:c, :u, CAST(CAST(:period AS text) AS uuid), :decision_type, CAST(CAST(:decided AS text) AS date), CAST(CAST(:due AS text) AS date), NULL)
      ON CONFLICT (company_id, fiscal_period_id, decision_type, decision_date)
      DO UPDATE SET user_id = EXCLUDED.user_id, payment_due_date = EXCLUDED.payment_due_date, archived_at = NULL
      RETURNING id
    """,
    {
      "c": ctx.company_id,
      "u": ctx.user.id,
      "period": body.fiscal_period_id,
      "decision_type": body.decision_type,
      "decided": body.decision_date,
      "due": body.payment_due_date,
    },
  )
  if saved.first is not None:
    saved = await _read_notice(ctx.session, ctx.company_id, str(saved.first["id"]))
  if saved.first is None:
    return _internal_error(ctx, "tax assessment notice upsert failed", saved.error or _NO_ROWS)
  notice = _notice(saved.first)

  reactivated = await _update_linked_deadlines(
    ctx,
    notice["id"],
    {"title": _kvarskatt_title(body.decision_type, fiscal_period.first["name"]), "due": body.payment_due_date},
    dismissed_at=None,
    set_dismissed=True,
  )
  if reactivated.error is not None:
    return _internal_error(ctx, "linked deadline reactivation failed", reactivated.error)

  if (refused := await _regenerate(ctx)) is not None:
    return refused
  return JSONResponse({"data": notice}, status_code=201)


async def _update_linked_deadlines(
  ctx: RouteContext, notice_id: str, values: dict[str, str], *, dismissed_at: datetime | None, set_dismissed: bool
) -> DbResult:
  """The notice's open deadlines take its title and date; `set_dismissed` also writes `dismissed_at`."""
  dismissed = ", dismissed_at = :dismissed_at" if set_dismissed else ""
  return await attempt(
    ctx.session,
    f"""
      UPDATE deadlines SET title = :title, due_date = CAST(CAST(:due AS text) AS date){dismissed}
       WHERE company_id = :c AND tax_assessment_notice_id = CAST(CAST(:n AS text) AS uuid) AND is_completed = false
    """,
    {**values, "c": ctx.company_id, "n": notice_id} | ({"dismissed_at": dismissed_at} if set_dismissed else {}),
  )


@router.patch("/tax-assessment-notices/{notice_id}", summary="Update or archive a tax assessment notice", response_model=None)
@with_route_context("tax-assessment-notice.update", require_write=True)
async def update_notice(request: Request, ctx: RouteContext, notice_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, UpdateTaxAssessmentNoticeSchema, log=ctx.log, operation="tax-assessment-notice.update"))
  except ValidationFailed as failed:
    return failed.response

  found = await _read_notice(ctx.session, ctx.company_id, notice_id)
  if found.error is not None:
    return _internal_error(ctx, "tax assessment notice lookup failed", found.error)
  if found.first is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  existing = _notice(found.first)

  if "fiscal_period_id" in body:
    fiscal_period = await _read_fiscal_period(ctx.session, ctx.company_id, body["fiscal_period_id"])
    if fiscal_period.error is not None:
      return _internal_error(ctx, "fiscal period lookup failed", fiscal_period.error)
    if fiscal_period.first is None:
      return error_response_from_code("FISCAL_PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  merged = {key: body.get(key, existing[key]) for key in ("fiscal_period_id", "decision_type", "decision_date", "payment_due_date")}
  if merged["payment_due_date"] < merged["decision_date"]:
    issue = {"field": "payment_due_date", "message": "Förfallodagen får inte vara tidigare än beslutsdagen", "code": "custom"}
    return JSONResponse({"error": "Validation failed", "type": "validation_error", "errors": [issue]}, status_code=400)

  set_archived = "archived" in body
  archived_at = datetime.now(UTC) if body.get("archived") else None
  updated = await attempt(
    ctx.session,
    f"""
      UPDATE tax_assessment_notices
         SET fiscal_period_id = CAST(CAST(:fiscal_period_id AS text) AS uuid), decision_type = :decision_type,
             decision_date = CAST(CAST(:decision_date AS text) AS date), payment_due_date = CAST(CAST(:payment_due_date AS text) AS date)
             {", archived_at = :archived_at" if set_archived else ""}
       WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c RETURNING id
    """,
    {**merged, "id": notice_id, "c": ctx.company_id} | ({"archived_at": archived_at} if set_archived else {}),
  )
  if updated.first is not None:
    updated = await _read_notice(ctx.session, ctx.company_id, notice_id)
  if updated.first is None:
    return _internal_error(ctx, "tax assessment notice update failed", updated.error or _NO_ROWS)
  notice = _notice(updated.first)

  title = _kvarskatt_title(notice["decision_type"], (notice["fiscal_period"] or {}).get("name", "")).rstrip()
  linked = await _update_linked_deadlines(
    ctx, notice_id, {"title": title, "due": notice["payment_due_date"]}, dismissed_at=archived_at, set_dismissed=set_archived
  )
  if linked.error is not None:
    return _internal_error(ctx, "linked deadline update failed", linked.error)

  if (refused := await _regenerate(ctx)) is not None:
    return refused
  return JSONResponse({"data": notice})
