"""The declarations and the SIE file (ports of src/app/api/reports/{ink2,ne-bilaga,kassaflodesanalys,kassaflodesanalys/pdf,
periodisk-sammanstallning,periodisk-sammanstallning/csv,sie-export}/route.ts), registered on the reports router:

GET /reports/ink2, /reports/ne-bilaga                                       ?period_id; ?format=sru for the two SRU files, zipped
GET /reports/kassaflodesanalys, /reports/kassaflodesanalys/pdf              ?period_id
GET /reports/periodisk-sammanstallning, /reports/periodisk-sammanstallning/csv   ?periodType, ?year, ?period
GET /reports/sie-export                                                     ?period_id, ?exclude_closing=true, ?encoding=cp437
"""

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, NamedTuple

from fastapi import Request
from starlette.responses import Response

from api.accounts.account_classifier import js_parse_int
from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.file_response import file_response
from api.common.invariants.org_number import FilingIdentityError
from api.common.route_context import RouteContext, with_route_context
from api.reports import filing_report_service, kassaflodesanalys_pdf, periodisk_sammanstallning, sie_export
from api.reports import service as reports
from api.reports.balance_endpoints import PDF_PERIOD_UNREADABLE, PERIOD_ID_REQUIRED, SETTINGS_MISSING
from api.reports.endpoints import data_response, plain_error, refused, router, search_param, user_error
from api.reports.repository import ReportRepository
from api.tax.ink2 import engine as ink2_engine
from api.tax.ink2 import sru_generator as ink2_sru
from api.tax.ne_bilaga import engine as ne_engine
from api.tax.ne_bilaga import sru_generator as ne_sru

__all__ = ["router"]


def _asks_for_sru(request: Request) -> bool:
  return search_param(request, "format") == "sru"


def _reason(error: Exception) -> dict[str, Any]:
  reason = get_error_message(error)
  return {} if reason is UNDEFINED else {"reason": reason}


@router.get("/reports/ink2", summary="The INK2 of a fiscal period, or its SRU files", response_model=None)
@with_route_context("report.ink2", require_complete_ledger=_asks_for_sru)
async def get_ink2(request: Request, ctx: RouteContext) -> Response:
  async def declare(period_id: str) -> Mapping[str, Any]:
    return await ink2_engine.generate_ink2_declaration(ctx.session, ctx.company_id, period_id)

  def files(declaration: Mapping[str, Any]) -> tuple[Mapping[str, Any], str]:
    return ink2_sru.generate_sru_submission(declaration), ink2_sru.get_zip_filename(declaration)

  return await _declaration(request, ctx, declare, files, "TAX_DECL_INK2_SRU_BLOCKED", "ink2")


@router.get("/reports/ne-bilaga", summary="The NE-bilaga of a fiscal period, or its SRU files", response_model=None)
@with_route_context("report.ne_bilaga", require_complete_ledger=_asks_for_sru)
async def get_ne_bilaga(request: Request, ctx: RouteContext) -> Response:
  async def declare(period_id: str) -> Mapping[str, Any]:
    return await ne_engine.generate_ne_declaration(ctx.session, ctx.company_id, period_id)

  def files(declaration: Mapping[str, Any]) -> tuple[Mapping[str, Any], str]:
    return ne_sru.generate_ne_sru_submission(declaration), ne_sru.get_zip_filename(declaration)

  return await _declaration(request, ctx, declare, files, "TAX_DECL_NE_SRU_BLOCKED", "ne-bilaga")


async def _declaration(
  request: Request,
  ctx: RouteContext,
  declare: Callable[[str], Awaitable[Mapping[str, Any]]],
  files: Callable[[Mapping[str, Any]], tuple[Mapping[str, Any], str]],
  blocked_code: str,
  name: str,
) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  try:
    declaration = await declare(period_id)
    if not _asks_for_sru(request):
      return data_response(declaration)
    submission, filename = files(declaration)
    archive = filing_report_service.build_sru_zip(submission)
    return file_response(archive, filename=filename, content_type="application/zip", headers={"X-Request-Id": ctx.request_id})
  except (ink2_sru.Ink2SruBlockedError, ne_sru.NESruBlockedError) as error:
    return refused(ctx, blocked_code, details=_reason(error))
  except FilingIdentityError as error:
    return refused(ctx, error.code)
  except Exception as error:
    ctx.log.error(  # noqa: TRY400 - log.error, as the TS logged it
      f"{name} declaration generation failed", error=str(error), periodId=period_id, format=search_param(request, "format") or "json"
    )
    return refused(ctx, "TAX_DECL_GENERATION_FAILED", details=_reason(error))


@router.get("/reports/kassaflodesanalys", summary="The kassaflödesanalys beside last year's", response_model=None)
@with_route_context("report.kassaflodesanalys")
async def get_kassaflodesanalys(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  try:
    return data_response(await reports.generate_kassaflodesanalys_with_statement(ctx.session, ctx.company_id, period_id, include_previous_year=True))
  except Exception as error:
    return user_error(error)


@router.get("/reports/kassaflodesanalys/pdf", summary="The kassaflödesanalys as PDF", response_model=None)
@with_route_context("report.kassaflodesanalys.pdf", require_complete_ledger=True)
async def get_kassaflodesanalys_pdf(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  repository = ReportRepository(ctx.session)
  company = await repository.company_settings(ctx.company_id)
  if company is None:
    return plain_error(SETTINGS_MISSING, 404)
  # An identifiable period is part of räkenskapsinformation (BFL 7 kap): no PDF that cannot be archived with its period.
  if await repository.fiscal_period(ctx.company_id, period_id) is None:
    return plain_error(PDF_PERIOD_UNREADABLE, 400)
  try:
    report = await reports.generate_kassaflodesanalys_with_statement(ctx.session, ctx.company_id, period_id, include_previous_year=True)
    pdf = await kassaflodesanalys_pdf.render_kassaflodesanalys_pdf(report=report, company=company, generated_at=datetime.now(UTC).isoformat())
    return file_response(pdf, filename=f"kassaflodesanalys-{report['period_start']}.pdf", content_type="application/pdf")
  except Exception as error:
    return user_error(error)


class _PsPeriod(NamedTuple):
  type: str
  year: int
  number: int


class _PsRefusedError(Exception):
  def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


def _ps_period(request: Request) -> _PsPeriod:
  """The asked for month ('monthly', 1-12) or quarter ('quarterly', 1-4)."""
  period_type, year_text, number_text = (search_param(request, name) for name in ("periodType", "year", "period"))
  if not period_type or not year_text or not number_text:
    raise _PsRefusedError("PS_REPORT_MISSING_PARAMS")
  last = {"monthly": 12, "quarterly": 4}.get(period_type)
  if last is None:
    raise _PsRefusedError("PS_REPORT_INVALID_PERIOD_TYPE", {"received": period_type})
  year, number = js_parse_int(year_text), js_parse_int(number_text)
  if year is None or not 2000 <= year <= 2100:
    raise _PsRefusedError("PS_REPORT_INVALID_YEAR", {"received": year_text})
  if number is None:
    raise _PsRefusedError("PS_REPORT_INVALID_PERIOD", {"received": number_text})
  if not 1 <= number <= last:
    raise _PsRefusedError("PS_REPORT_INVALID_PERIOD", {"periodType": period_type, "received": number, "allowed": f"1-{last}"})
  return _PsPeriod(period_type, year, number)


def _refused_ps(ctx: RouteContext, code: str, details: dict[str, Any] | None) -> Response:
  return refused(ctx, code, details=details) if details else refused(ctx, code)


@router.get("/reports/periodisk-sammanstallning", summary="The periodisk sammanställning, reconciled with the momsdeklaration", response_model=None)
@with_route_context("report.periodisk_sammanstallning")
async def get_periodisk_sammanstallning(request: Request, ctx: RouteContext) -> Response:
  try:
    asked = _ps_period(request)
  except _PsRefusedError as error:
    return _refused_ps(ctx, error.code, error.details)
  try:
    report = await periodisk_sammanstallning.generate_periodisk_sammanstallning(ctx.session, ctx.company_id, asked.type, asked.year, asked.number)
    return data_response(await periodisk_sammanstallning.reconcile_ps_against_vat_declaration(ctx.session, ctx.company_id, report))
  except Exception as error:
    ctx.log.error(  # noqa: TRY400 - log.error, as the TS logged it
      "periodisk sammanställning calculation failed", error=str(error), periodType=asked.type, year=asked.year, period=asked.number
    )
    return refused(ctx, "PS_REPORT_GENERATION_FAILED", details=_reason(error))


@router.get("/reports/periodisk-sammanstallning/csv", summary="The SKV574008 file for Skatteverket", response_model=None)
@with_route_context("report.periodisk_sammanstallning.csv", require_complete_ledger=True)
async def get_periodisk_sammanstallning_csv(request: Request, ctx: RouteContext) -> Response:
  """Refused while the report has a blocking warning."""
  try:
    asked = _ps_period(request)
  except _PsRefusedError as error:
    # Only an unknown period type says what it received here.
    return _refused_ps(ctx, error.code, error.details if error.code == "PS_REPORT_INVALID_PERIOD_TYPE" else None)
  op = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  params = {"period_type": asked.type, "year": asked.year, "period": asked.number}
  outcome = await filing_report_service.get_periodisk_sammanstallning_csv(op, params)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return refused(ctx, "PS_REPORT_GENERATION_FAILED")
  made = outcome.data
  return file_response(made["bytes"], filename=made["filename"], content_type=made["contentType"], headers={"X-Request-Id": ctx.request_id})


@router.get("/reports/sie-export", summary="A fiscal period as a SIE 4 file", response_model=None)
@with_route_context("report.sie_export")
async def get_sie_export(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  company = await ReportRepository(ctx.session).company_settings(ctx.company_id)
  if company is None:
    return refused(ctx, "SIE_EXPORT_COMPANY_NOT_FOUND")
  options = {
    "fiscal_period_id": period_id,
    "company_name": company["company_name"] or "Unknown",
    "org_number": company["org_number"],
    "exclude_year_end_closing": search_param(request, "exclude_closing") == "true",
  }
  try:
    content = await sie_export.generate_sie_export(ctx.session, ctx.company_id, options)
    if search_param(request, "encoding") == "cp437":
      body, content_type = sie_export.encode_sie_to_cp437(content), "application/octet-stream"
    else:
      body, content_type = content.encode(), "text/plain; charset=utf-8"
    return file_response(body, filename=f"export_{period_id}.se", content_type=content_type, headers={"X-Request-Id": ctx.request_id})
  except Exception as error:
    ctx.log.error("sie export generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "SIE_EXPORT_FAILED", details=_reason(error))
