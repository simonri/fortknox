"""The momsdeklaration (ports of src/app/api/reports/vat-declaration/{.,eskd,pdf,filings,rc-basis-gaps}/route.ts), registered on the
reports router:

GET                /reports/vat-declaration                  ?periodType, ?year, ?period (?fiscal_period_id when yearly)
GET                /reports/vat-declaration/eskd, /pdf       the same period, as the file to upload and as a reading copy
GET, POST, DELETE  /reports/vat-declaration/filings          the record of which periods are filed
GET                /reports/vat-declaration/rc-basis-gaps    the verifikat whose reverse-charge basis is missing
"""

from datetime import UTC, datetime
from typing import Any, NamedTuple

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.accounts.account_classifier import js_parse_int
from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.periods import MarkVatFilingSchema, VatFilingPeriodSchema
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.file_response import file_response
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.reports import filing_report_service, rc_basis_gaps, vat_declaration
from api.reports.balance_endpoints import SETTINGS_MISSING
from api.reports.endpoints import data_response, plain_error, refused, router, search_param
from api.reports.period_dates import format_period_label
from api.reports.repository import ReportRepository
from api.reports.vat_declaration_pdf import render_vat_declaration_pdf
from api.reports.vat_manual_filing import build_manual_filing_rows
from api.vat import filed_period_changes, filing_record_store, kontantmetod_cutoff_vat_facts, rc_basis_supplier_default

__all__ = ["router"]

_LAST_PERIOD = {"monthly": 12, "quarterly": 4, "yearly": 1}


class VatPeriodAsked(NamedTuple):
  type: str
  year: int
  number: int
  # Helårsmoms is declared per räkenskapsår, so a yearly period takes the bounds of the one asked for. Ignored otherwise.
  fiscal_period_id: str | None


def _failed(ctx: RouteContext, message: str, error: Exception, asked: VatPeriodAsked) -> JSONResponse:
  ctx.log.error(message, error=str(error), periodType=asked.type, year=asked.year, period=asked.number)
  reason = get_error_message(error)
  return refused(ctx, "VAT_REPORT_GENERATION_FAILED", details={} if reason is UNDEFINED else {"reason": reason})


@router.get("/reports/vat-declaration", summary="The momsdeklaration of a period", response_model=None)
@with_route_context("report.vat_declaration")
async def get_vat_declaration(request: Request, ctx: RouteContext) -> Response:
  period_type, year_text, number_text = (search_param(request, name) for name in ("periodType", "year", "period"))
  if not period_type or not year_text or not number_text:
    return refused(ctx, "VAT_REPORT_MISSING_PARAMS")
  last = _LAST_PERIOD.get(period_type)
  if last is None:
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD_TYPE", details={"received": period_type})
  year, number = js_parse_int(year_text), js_parse_int(number_text)
  if year is None or not 2000 <= year <= 2100:
    return refused(ctx, "VAT_REPORT_INVALID_YEAR", details={"received": year_text})
  if number is None:
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD", details={"received": number_text})
  if not 1 <= number <= last:
    allowed = "1" if last == 1 else f"1-{last}"
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD", details={"periodType": period_type, "received": number, "allowed": allowed})
  asked = VatPeriodAsked(period_type, year, number, search_param(request, "fiscal_period_id"))
  try:
    declaration = await _declaration(ctx, asked)
    # Read for the review surface only, never inside calculate_vat_declaration, which the filing paths use.
    cutoff = await kontantmetod_cutoff_vat_facts.fetch_kontantmetod_cutoff_vat_facts(
      ctx.session, ctx.company_id, declaration["period"]["start"], declaration["period"]["end"]
    )
    label = format_period_label(asked.type, year, number)  # type: ignore[arg-type]
    return data_response({**declaration, **({"kontantmetodCutoff": cutoff} if cutoff else {}), "periodLabel": label})
  except Exception as error:
    return _failed(ctx, "vat declaration calculation failed", error, asked)


async def _declaration(ctx: RouteContext, asked: VatPeriodAsked) -> dict[str, Any]:
  return await vat_declaration.calculate_vat_declaration(
    ctx.session, ctx.company_id, asked.type, asked.year, asked.number, fiscal_period_id=asked.fiscal_period_id
  )


def _file_period(request: Request) -> VatPeriodAsked | JSONResponse:
  """The period of a file door, whose refusals are bare strings and which leaves the ranges to the computation."""
  period_type, year_text, number_text = (search_param(request, name) for name in ("periodType", "year", "period"))
  if not period_type or not year_text or not number_text:
    return plain_error("periodType, year, and period are required", 400)
  if period_type not in _LAST_PERIOD:
    return plain_error("Invalid periodType", 400)
  year, number = js_parse_int(year_text), js_parse_int(number_text)
  if year is None or number is None:
    return plain_error("Invalid year or period", 400)
  return VatPeriodAsked(period_type, year, number, search_param(request, "fiscal_period_id"))


@router.get("/reports/vat-declaration/eskd", summary="The eSKDUpload file for skatteverket.se", response_model=None)
@with_route_context("reports.vat-declaration.eskd", require_complete_ledger=True)
async def get_vat_declaration_eskd(request: Request, ctx: RouteContext) -> Response:
  asked = _file_period(request)
  if isinstance(asked, JSONResponse):
    return asked
  op = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  params = {"period_type": asked.type, "year": asked.year, "period": asked.number, "fiscal_period_id": asked.fiscal_period_id}
  outcome = await filing_report_service.get_vat_eskd_file(op, params)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  file = outcome.data
  return file_response(file["bytes"], filename=file["filename"], content_type=file["contentType"])


@router.get("/reports/vat-declaration/pdf", summary="The momsdeklaration as a PDF for filing by hand", response_model=None)
@with_route_context("reports.vat-declaration.pdf", require_complete_ledger=True)
async def get_vat_declaration_pdf(request: Request, ctx: RouteContext) -> Response:
  asked = _file_period(request)
  if isinstance(asked, JSONResponse):
    return asked
  company = await ReportRepository(ctx.session).company_settings(ctx.company_id)
  if company is None:
    return plain_error(SETTINGS_MISSING, 404)
  declaration = await _declaration(ctx, asked)
  period = declaration["period"]
  pdf = await render_vat_declaration_pdf(
    rows=build_manual_filing_rows(declaration["rutor"]),
    period=period,
    period_label=format_period_label(asked.type, asked.year, asked.number),  # type: ignore[arg-type]
    company=company,
    generated_at=datetime.now(UTC).isoformat(),
  )
  return file_response(pdf, filename=f"momsdeklaration-{period['start']}--{period['end']}.pdf", content_type="application/pdf")


@router.get("/reports/vat-declaration/filings", summary="Which VAT periods are filed, and what changed in them since", response_model=None)
@with_route_context("report.vat_filings.list")
async def list_vat_filings(request: Request, ctx: RouteContext) -> Response:
  return data_response(await filed_period_changes.list_vat_filings_with_changes(ctx.session, ctx.company_id))


@router.post("/reports/vat-declaration/filings", summary="Record a VAT period as filed by hand", response_model=None)
@with_route_context("report.vat_filings.mark", require_write=True)
async def mark_vat_filing(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, MarkVatFilingSchema)
  except ValidationFailed as failed:
    return failed.response
  filing = {"periodType": body.period_type, "year": body.year, "period": body.period, "filedOn": body.filed_on, "userId": ctx.user.id}
  # An omitted reference keeps the stored one; null clears it.
  if "reference" in body.model_fields_set:
    filing["reference"] = body.reference
  result = await filing_record_store.mark_vat_period_filed(ctx.session, ctx.company_id, filing)
  if not result["ok"]:
    return refused(ctx, result["code"])
  return JSONResponse(to_js_value({"data": result["record"], "created": result["created"], "changed": result["changed"]}))


@router.delete("/reports/vat-declaration/filings", summary="Undo a filing recorded by hand", response_model=None)
@with_route_context("report.vat_filings.unmark", require_write=True)
async def unmark_vat_filing(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, VatFilingPeriodSchema)
  except ValidationFailed as failed:
    return failed.response
  period = {"periodType": query.period_type, "year": query.year, "period": query.period}
  result = await filing_record_store.unmark_vat_period_filed(ctx.session, ctx.company_id, period)
  if not result["ok"]:
    return refused(ctx, result["code"])
  return data_response({"deadline_id": result["deadline_id"]})


@router.get("/reports/vat-declaration/rc-basis-gaps", summary="The verifikat whose reverse-charge basis is missing", response_model=None)
@with_route_context("report.vat_declaration.rc_basis_gaps")
async def get_rc_basis_gaps(request: Request, ctx: RouteContext) -> Response:
  period_type, year_text, number_text = (search_param(request, name) for name in ("periodType", "year", "period"))
  if not period_type or not year_text or not number_text:
    return refused(ctx, "VAT_REPORT_MISSING_PARAMS")
  if period_type not in _LAST_PERIOD:
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD_TYPE", details={"received": period_type})
  year, number = js_parse_int(year_text), js_parse_int(number_text)
  if year is None or number is None:
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD", details={"year": year_text, "period": number_text})
  asked = VatPeriodAsked(period_type, year, number, search_param(request, "fiscal_period_id"))
  try:
    found = await rc_basis_gaps.find_rc_basis_gaps(
      ctx.session, ctx.company_id, asked.type, year, number, fiscal_period_id=asked.fiscal_period_id
    )
    return data_response({"gaps": [{**gap, "supplierDefault": default} for gap, default in zip(found, await _pickers(ctx, found), strict=True)]})
  except Exception as error:
    return _failed(ctx, "rc-basis-gaps detection failed", error, asked)


async def _pickers(ctx: RouteContext, gaps: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
  """Where each gap's Korrigera picker starts. A failed read starts every picker empty, which only asks the person to choose."""
  try:
    async with ctx.session.begin_nested():
      defaults = await rc_basis_supplier_default.rc_basis_supplier_defaults(ctx.session, ctx.company_id, [gap["entryId"] for gap in gaps])
  except Exception as error:
    ctx.log.warning("rc-basis-gaps supplier defaults unavailable, pickers start empty", error=str(error))
    defaults = {}
  return [defaults.get(gap["entryId"]) for gap in gaps]
