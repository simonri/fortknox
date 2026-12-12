"""The fiscal-period routes (ports of src/app/api/bookkeeping/fiscal-periods/**/route.ts, bookkeeping.api.01): list
and create räkenskapsår, re-date, lock, unlock, klarmarkera and its undo, the posted-entry count, the opening-balance
review, the period status for a date, the fiscal-year reset and the year-end.

GET /bookkeeping/fiscal-periods keeps its legacy `{ error: string }` failure shape; the operation-shaped routes answer
the canonical `{ error: { code, message } }` envelope through the operations' session door.
"""

import re
from typing import Annotated, Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import fiscal_year_reset, fiscal_year_service, period_service, year_end_service
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row
from api.closing import service as closing
from api.common.api_schemas.periods import CreateFiscalPeriodSchema
from api.common.api_schemas.tail import FiscalYearResetSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, ZString, min_len, regex, uuid, zod_output
from api.logging import Logger
from api.sie import service as sie_service
from api.vat import service as vat

_PERIOD_PREFIX = "/bookkeeping/fiscal-periods"


def _session_door(outcome: OperationOutcome, log: Logger, request_id: str) -> Response:
  return operations.session_failure_response(outcome, log, request_id)


def _operation_context(ctx: RouteContext, log: Logger) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)


# ── GET / POST /bookkeeping/fiscal-periods ───────────────────────────────────────────────────────────────────


@router.get(_PERIOD_PREFIX, summary="The company's räkenskapsår, newest first", response_model=None)
@with_route_context("period.list")
async def list_fiscal_periods(ctx: RouteContext) -> Response:
  try:
    async with ctx.session.begin_nested():
      rows = (
        (await ctx.session.execute(text("SELECT * FROM fiscal_periods WHERE company_id = :c ORDER BY period_start DESC"), {"c": ctx.company_id}))
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)
  return JSONResponse({"data": [pg_row(r) for r in rows]})


@router.post(_PERIOD_PREFIX, summary="Create a räkenskapsår", response_model=None)
@with_route_context("period.create", require_write=True)
async def create_fiscal_period(request: Request, ctx: RouteContext) -> Response:
  """The rules (BFL 3 kap. shape, contiguity, overlap 409, the previous_period_id chain relink, the
  PRIOR_FISCAL_YEAR_STILL_OPEN advisory) live in fiscal_year_service, shared with the v1 operation and the MCP tool."""
  try:
    body = zod_output(await validate_body(request, CreateFiscalPeriodSchema))
  except ValidationFailed as e:
    return e.response

  outcome = await fiscal_year_service.create_fiscal_period(_operation_context(ctx, ctx.log), body)
  if not outcome.ok:
    return _session_door(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})

  data = outcome.data["fiscal_period"]
  warnings = [{"code": w["code"], "message": w["message_sv"]} for w in outcome.warnings]
  return JSONResponse({"data": data, "warnings": warnings} if warnings else {"data": data})


# ── GET /bookkeeping/fiscal-periods/period-status ────────────────────────────────────────────────────────────


@router.get(f"{_PERIOD_PREFIX}/period-status", summary="Whether a verifikation dated `date` could be posted now", response_model=None)
@with_route_context("period.status_for_date")
async def period_status(request: Request, ctx: RouteContext) -> Response:
  """Read-only preview mirroring resolve_period_status_for_date / the DB triggers, plus the covering period's label so
  the UI can show "flyttas till <år>" before a write is attempted."""
  values = request.query_params.getlist("date")
  date = values[0] if values else None
  if not date or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date, re.ASCII):
    return JSONResponse({"error": "Ogiltigt datum (förväntat ÅÅÅÅ-MM-DD)"}, status_code=400)

  try:
    status = await period_service.resolve_period_status_for_date(ctx.session, ctx.company_id, date)

    period_name: str | None = None
    if status.period_id:
      try:
        async with ctx.session.begin_nested():
          names = (
            await ctx.session.execute(
              text("SELECT name FROM fiscal_periods WHERE id = CAST(:id AS text)::uuid AND company_id = :c"),
              {"id": status.period_id, "c": ctx.company_id},
            )
          ).all()
        period_name = names[0][0] if len(names) == 1 else None
      except DBAPIError:
        period_name = None

    # The momsperiod the date lies in when its declaration is on record as filed: filing locks nothing, so an open
    # date there still posts and changes a declaration already filed. None when none is, and when the filing record
    # could not be read: the lock verdict is the answer, this is what the screen adds to it.
    filed_vat: Any = None
    try:
      async with ctx.session.begin_nested():
        filed_vat = (await vat.filed_vat_periods_of_dates(ctx.session, ctx.company_id, [date])).get(date)
    except Exception as e:
      ctx.log.warning("filed VAT period lookup failed for a period status", date=date, error=str(e))

    return JSONResponse(
      {"data": {"status": status.status, "period_id": status.period_id, "lock_date": status.lock_date, "period_name": period_name, "filed_vat": filed_vat}}
    )
  except Exception as err:
    return JSONResponse({"error": {"code": "PERIOD_STATUS_ERROR", "message": get_error_message(err)}}, status_code=500)


# ── PATCH /bookkeeping/fiscal-periods/{id} ───────────────────────────────────────────────────────────────────


class UpdateFiscalPeriodSchema(ZodModel):
  name: Annotated[ZString, min_len(1)] = OMIT
  period_start: Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "Startdatum måste vara i format ÅÅÅÅ-MM-DD")] = OMIT
  period_end: Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "Slutdatum måste vara i format ÅÅÅÅ-MM-DD")] = OMIT


@router.patch(f"{_PERIOD_PREFIX}/{{period_id}}", summary="Rename or re-date an open räkenskapsår", response_model=None)
@with_route_context("period.update", require_write=True)
async def update_fiscal_period(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """Closed/locked years never change except the earliest year's start within its month, dates never move under
  posted verifikat, BFL 3 kap. shape, enskild firma calendar year, overlap 409: fiscal_year_service, shared with the
  v1 operation and the MCP tool."""
  op_log = ctx.log.bind(periodId=period_id)
  try:
    body = zod_output(await validate_body(request, UpdateFiscalPeriodSchema))
  except ValidationFailed as e:
    return e.response

  outcome = await fiscal_year_service.update_fiscal_period(_operation_context(ctx, op_log), period_id, body)
  if not outcome.ok:
    return _session_door(outcome, op_log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


@router.delete(f"{_PERIOD_PREFIX}/{{period_id}}", summary="Remove an empty first räkenskapsår", response_model=None)
@with_route_context("period.delete", require_write=True)
async def delete_fiscal_period(ctx: RouteContext, period_id: str) -> Response:
  """Remove the company's first räkenskapsår while it holds nothing (crm#1450), e.g. an empty year an older
  onboarding seeded before the company existed. Every rule lives in delete_empty_fiscal_period (shared with
  fiscal-periods.delete and gnubok_delete_fiscal_period); a refusal names each blocker in Swedish. Ported early by
  bookkeeping.delta.02 (the route is bookkeeping.delta.03's row)."""
  op_log = ctx.log.bind(periodId=period_id)
  outcome = await fiscal_year_service.delete_empty_fiscal_period(_operation_context(ctx, op_log), period_id)
  if not outcome.ok:
    return _session_door(outcome, op_log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


# ── POST lock / unlock / close-external / reopen-external ────────────────────────────────────────────────────


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/lock", summary="Lock a räkenskapsår", response_model=None)
@with_route_context("period.lock", require_write=True)
async def lock_fiscal_period(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    period = await period_service.lock_period(ctx.session, ctx.company_id, ctx.user.id, period_id)
    return JSONResponse({"data": period})
  except Exception as err:
    # lock_period's refusals carry their codes (PERIOD_NOT_FOUND, PERIOD_ALREADY_CLOSED, PERIOD_LOCK_ALREADY_LOCKED,
    # and PERIOD_HAS_UNBOOKED_TRANSACTIONS with the count in its sentence).
    return error_response(err, op_log, request_id=ctx.request_id)


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/unlock", summary="Unlock a locked, not closed, räkenskapsår", response_model=None)
@with_route_context("period.unlock", require_write=True)
async def unlock_fiscal_period(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  outcome = await fiscal_year_service.unlock_fiscal_period(_operation_context(ctx, op_log), period_id)
  if not outcome.ok:
    return _session_door(outcome, op_log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/close-external", summary="Klarmarkera: mark an imported year closed elsewhere", response_model=None)
@with_route_context("period.close_external", require_write=True)
async def close_fiscal_period_externally(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  outcome = await fiscal_year_service.close_fiscal_period_externally(_operation_context(ctx, op_log), period_id)
  if not outcome.ok:
    return _session_door(outcome, op_log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/reopen-external", summary="Undo klarmarkera", response_model=None)
@with_route_context("period.reopen_external", require_write=True)
async def reopen_externally_closed_fiscal_period(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  outcome = await fiscal_year_service.reopen_externally_closed_fiscal_period(_operation_context(ctx, op_log), period_id)
  if not outcome.ok:
    return _session_door(outcome, op_log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


# ── GET /bookkeeping/fiscal-periods/{id}/entry-count ─────────────────────────────────────────────────────────


@router.get(f"{_PERIOD_PREFIX}/{{period_id}}/entry-count", summary="Posted and reversed verifikat in a räkenskapsår", response_model=None)
@with_route_context("period.entry_count")
async def entry_count(ctx: RouteContext, period_id: str) -> Response:
  try:
    async with ctx.session.begin_nested():
      found = (
        await ctx.session.execute(
          text("SELECT id FROM fiscal_periods WHERE id = CAST(:id AS text)::uuid AND company_id = :c"), {"id": period_id, "c": ctx.company_id}
        )
      ).all()
  except DBAPIError:
    found = []
  if len(found) != 1:
    return JSONResponse({"error": "Räkenskapsår hittades inte"}, status_code=404)

  try:
    async with ctx.session.begin_nested():
      count = (
        await ctx.session.execute(
          text(
            "SELECT count(*) FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:id AS text)::uuid AND status IN ('posted', 'reversed')"
          ),
          {"id": period_id, "c": ctx.company_id},
        )
      ).scalar_one()
  except DBAPIError as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)

  return JSONResponse({"data": {"posted_count": count or 0}})


# ── POST /bookkeeping/fiscal-periods/{id}/opening-balance-review ─────────────────────────────────────────────


class ReviewSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  reviewToken: Annotated[ZString, uuid()]
  expectedEntryId: Annotated[ZString, uuid()] | None


def _sqlstate(err: BaseException) -> str | None:
  code = getattr(err, "sqlstate", None) or getattr(getattr(err, "orig", None), "sqlstate", None)
  return code if isinstance(code, str) else None


_UUID_CHECK = re.compile(
  r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$",
  re.ASCII,
)


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/opening-balance-review", summary="Confirm the manual opening-balance review", response_model=None)
@with_route_context("period.opening_balance.review", require_write=True)
async def opening_balance_review(request: Request, ctx: RouteContext, period_id: str) -> Response:
  if not _UUID_CHECK.match(period_id):
    return JSONResponse({"error": "Ogiltigt räkenskapsår."}, status_code=400)
  try:
    body = await validate_body(request, ReviewSchema)
  except ValidationFailed as e:
    return e.response
  try:
    async with ctx.session.begin_nested():
      await sie_service.acknowledge_sie_opening_balance_review(
        ctx.session, ctx.company_id, UUID(period_id), ctx.user.id, body.reviewToken, body.expectedEntryId
      )
  except Exception as err:
    code = _sqlstate(err)
    status = 403 if code == "42501" else 404 if code == "P0002" else 409 if code in ("40001", "55000", "55P03") else 500
    if status == 500:
      ctx.log.error("Opening balance review failed", error=repr(err))  # noqa: TRY400 - the TS log.error
    message = (
      "Endast ägare och administratörer kan bekräfta granskningen."
      if status == 403
      else "Räkenskapsåret hittades inte."
      if status == 404
      else "Underlaget har ändrats eller en import pågår. Ladda om och granska igen."
      if status == 409
      else "Granskningen kunde inte sparas. Försök igen."
    )
    return JSONResponse({"error": message}, status_code=status)
  return JSONResponse({"data": {"reviewed": True}})


# ── GET / POST /bookkeeping/fiscal-periods/{id}/reset ────────────────────────────────────────────────────────

_RESET_EXPECTED_CODES = {
  "FISCAL_YEAR_RESET_NOT_FOUND",
  "FISCAL_YEAR_RESET_FORBIDDEN",
  "FISCAL_YEAR_RESET_INELIGIBLE",
  "FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH",
  "FISCAL_YEAR_RESET_LINKED_ENTRIES",
}


def _known_reset_code(code: str | None) -> str:
  return code if code in _RESET_EXPECTED_CODES else "FISCAL_YEAR_RESET_FAILED"


@router.get(f"{_PERIOD_PREFIX}/{{period_id}}/reset", summary="Fiscal-year reset eligibility preview", response_model=None)
@with_route_context("period.reset.preview", uuid_params={"period_id": "FISCAL_YEAR_RESET_NOT_FOUND"})
async def reset_preview(ctx: RouteContext, period_id: str) -> Response:
  """Owner/admin-only, fail-closed preview: which guards block the reset, and what it would delete (voucher count)
  and detach (document links; the documents themselves are never deleted, BFL 7 kap)."""
  op_log = ctx.log.bind(periodId=period_id)
  result = await fiscal_year_reset.get_fiscal_year_reset_eligibility(ctx.session, ctx.company_id, period_id)
  if not result.ok:
    return error_response_from_code(_known_reset_code(result.code), op_log, request_id=ctx.request_id)
  return JSONResponse({"data": result.eligibility})


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/reset", summary="Reset a fiscal year: delete all its vouchers", response_model=None)
@with_route_context("period.reset.execute", require_write=True, uuid_params={"period_id": "FISCAL_YEAR_RESET_NOT_FOUND"})
async def reset_execute(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """Hard-deletes ALL vouchers in the open fiscal year. Requires the year's label restated as typed confirmation
  (confirm_name); every guard is enforced inside the reset service."""
  op_log = ctx.log.bind(periodId=period_id)
  try:
    body = await validate_body(request, FiscalYearResetSchema, log=op_log, operation="period.reset.execute")
  except ValidationFailed as e:
    return e.response

  result = await fiscal_year_reset.reset_fiscal_year(ctx.session, ctx.company_id, period_id, ctx.user.id, body.confirm_name)
  if not result.ok:
    details: Any = {"blockers": result.blockers} if result.blockers else None
    if details is None:
      return error_response_from_code(_known_reset_code(result.code), op_log, request_id=ctx.request_id)
    return error_response_from_code(_known_reset_code(result.code), op_log, request_id=ctx.request_id, details=details)

  op_log.info("fiscal year reset executed", deleted=result.deleted, detachedDocuments=result.detached_documents)
  return JSONResponse({"data": {"deleted": result.deleted, "detachedDocuments": result.detached_documents, "periodName": result.period_name}})


# ── GET / POST /bookkeeping/fiscal-periods/{id}/year-end ─────────────────────────────────────────────────────


@router.get(f"{_PERIOD_PREFIX}/{{period_id}}/year-end", summary="Year-end readiness and preview", response_model=None)
@with_route_context("period.year_end_preview", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def year_end_preview(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    # The TS ran both in Promise.all. One AsyncSession cannot run two statements at once, so they run in turn,
    # validation first: both are read-only, the answer is the same, and when both fail the first error surfaces
    # (DECISIONS 2026-11-16, year-end port).
    validation = await year_end_service.validate_year_end_readiness(ctx.session, ctx.company_id, ctx.user.id, period_id)
    preview = await year_end_service.preview_year_end_closing(ctx.session, ctx.company_id, ctx.user.id, period_id)
    # Real state only (accounted#180): "no tax booked" is for a profit year whose ledger, as it stands, carries
    # bolagsskatt. A failed check keeps the line: it is advisory and never blocks Verkställ.
    if preview.get("bolagsskattMissing"):
      try:
        if await closing.bolagsskatt_on_ledger(ctx.session, ctx.company_id, period_id) == 0:
          preview["bolagsskattMissing"] = False
      except Exception as tax_error:
        op_log.warning("bolagsskatt check for the year-end preview failed", error=str(tax_error))
    return JSONResponse({"data": {"validation": validation, "preview": preview}})
  except Exception as err:
    op_log.error("year-end preview failed", error=repr(err))
    if re.search(r"not found", str(err), re.I):
      return error_response_from_code("PERIOD_NOT_FOUND", op_log, request_id=ctx.request_id)
    return error_response_from_code("YEAR_END_PREVIEW_FAILED", op_log, request_id=ctx.request_id)


@router.post(f"{_PERIOD_PREFIX}/{{period_id}}/year-end", summary="Run the year-end closing", response_model=None)
@with_route_context("period.year_end", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def year_end_execute(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    # The TS passes the posting port's events context here (`() => ({linkBasis: linkBasisColumns('user_created')})`),
    # read only while POSTING_EVENTS is on. The port and link_basis_columns are bookkeeping.api.18 and the parameter
    # is year-end-service's (bookkeeping.delta.26), so this is the port's `off` path, the TS default.
    result = await year_end_service.execute_year_end_closing(ctx.session, ctx.company_id, ctx.user.id, period_id)
    return JSONResponse({"data": result})
  except Exception as err:
    message = str(err)
    # Matched on stable English keywords from the year-end service; the raw message never goes in details.
    if re.search(r"Next fiscal period already has opening balance", message, re.I):
      return error_response_from_code("YEAR_END_NEXT_PERIOD_HAS_IB", op_log, request_id=ctx.request_id)
    if re.search(r"No result accounts to close: period has no activity", message, re.I):
      return error_response_from_code(
        "YEAR_END_NO_ACTIVITY", op_log, request_id=ctx.request_id, reason="year-end blocked because the period has no posted result activity"
      )
    if re.search(r"prior.*open", message, re.I):
      return error_response_from_code("YEAR_END_PRIOR_PERIOD_OPEN", op_log, request_id=ctx.request_id)
    if re.search(r"not balanced|unbalanced", message, re.I):
      return error_response_from_code("YEAR_END_UNBALANCED_TRIAL", op_log, request_id=ctx.request_id)
    if re.search(r"not found", message, re.I):
      return error_response_from_code("PERIOD_NOT_FOUND", op_log, request_id=ctx.request_id)
    return error_response(err, op_log, request_id=ctx.request_id)
