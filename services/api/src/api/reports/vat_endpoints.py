"""The momsdeklaration (ports of src/app/api/reports/vat-declaration/{.,eskd,pdf,xlsx,filings,settlement-proposal,rc-basis-gaps,
ruta/[ruta]/sources}/route.ts), registered on the reports router:

GET                /reports/vat-declaration                  ?periodType, ?year, ?period (?fiscal_period_id when yearly)
GET                /reports/vat-declaration/eskd, /pdf, /xlsx   the same period, as the file to upload and as reading copies
GET, POST, DELETE  /reports/vat-declaration/filings          the record of which periods are filed
GET                /reports/vat-declaration/rc-basis-gaps    the verifikat whose reverse-charge basis is missing
GET                /reports/vat-declaration/settlement-proposal      the period's momsredovisning, to review and book
GET                /reports/vat-declaration/ruta/{ruta}/sources      the lines behind a ruta, 500 a page; the period, or ?fiscal_period_id
"""

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, NamedTuple
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.accounts.account_classifier import js_parse_int
from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.periods import MarkVatFilingSchema, VatFilingPeriodSchema
from api.common.db_error import db_error
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.file_response import file_response
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.shared_types import VAT_RUTA_LABELS
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.money import js_round2
from api.reports import filing_report_service, rc_basis_gaps, vat_declaration, vat_settlement
from api.reports.balance_endpoints import SETTINGS_MISSING
from api.reports.endpoints import data_response, plain_error, refused, router, search_param, user_error
from api.reports.period_dates import format_period_label
from api.reports.repository import ReportRepository
from api.reports.vat_accounts import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration_pdf import render_vat_declaration_pdf
from api.reports.vat_manual_filing import build_manual_filing_rows
from api.reports.vat_revenue_accounts import fetch_dynamic_vat_accounts
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, report_to_workbook, text_column, xlsx_filename
from api.vat import filed_period_changes, filing_record_store, kontantmetod_cutoff_vat_facts, rc_basis_supplier_default
from api.vat.declaration_totals_rpc import get_vat_ruta_source_lines

__all__ = ["router"]

_LAST_PERIOD = {"monthly": 12, "quarterly": 4, "yearly": 1}
_PAGE_LIMIT = 500
# Stricter than is_uuid, as the TS: the version and variant nibbles too.
_CURSOR_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.IGNORECASE)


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


@router.get("/reports/vat-declaration/xlsx", summary="The momsdeklaration's rutor as xlsx", response_model=None)
@with_route_context("report.vat_declaration.xlsx", require_complete_ledger=True)
async def get_vat_declaration_xlsx(request: Request, ctx: RouteContext) -> Response:
  asked = _file_period(request)
  if isinstance(asked, JSONResponse):
    return asked
  company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
  try:
    declaration = await _declaration(ctx, asked)
    workbook = await report_to_workbook(
      [
        {
          "name": f"Moms {format_period_label(asked.type, asked.year, asked.number)}",  # type: ignore[arg-type]
          "columns": [text_column("Ruta"), text_column("Beskrivning"), currency_column("Belopp")],
          "rows": list(declaration["rutor"].items()),
          "map_row": lambda row: [f"Ruta {row[0].removeprefix('ruta')}", VAT_RUTA_LABELS[row[0]], row[1]],
        }
      ]
    )
    filename = xlsx_filename("momsdeklaration", company_name, declaration["period"]["end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


@router.get("/reports/vat-declaration/settlement-proposal", summary="The momsredovisning that settles a VAT period", response_model=None)
@with_route_context("report.vat_settlement_proposal")
async def get_vat_settlement_proposal(request: Request, ctx: RouteContext) -> Response:
  """The editable lines that clear the period's 26xx accounts to 2650/1650. Booking is POST /bookkeeping/journal-entries with
  source_type 'vat_settlement', once the user has reviewed them."""
  period_type, year_text, number_text = (search_param(request, name) for name in ("periodType", "year", "period"))
  if not period_type or not year_text or not number_text:
    return refused(ctx, "VAT_REPORT_MISSING_PARAMS")
  last = _LAST_PERIOD.get(period_type)
  if last is None:
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD_TYPE", details={"received": period_type})
  year, number = js_parse_int(year_text), js_parse_int(number_text)
  if year is None or not 2000 <= year <= 2100:
    return refused(ctx, "VAT_REPORT_INVALID_YEAR", details={"received": year_text})
  if number is None or not 1 <= number <= last:
    return refused(ctx, "VAT_REPORT_INVALID_PERIOD", details={"periodType": period_type, "received": number_text})
  asked = VatPeriodAsked(period_type, year, number, search_param(request, "fiscal_period_id"))
  try:
    return data_response(
      await vat_settlement.build_vat_settlement_proposal(
        ctx.session,
        ctx.company_id,
        asked.type,  # type: ignore[arg-type]
        year,
        number,
        fiscal_period_id=asked.fiscal_period_id,
      )
    )
  except Exception as error:
    return _failed(ctx, "vat settlement proposal failed", error, asked)


@router.get("/reports/vat-declaration/ruta/{ruta}/sources", summary="The verifikat behind a ruta", response_model=None)
@with_route_context("report.vat_declaration.ruta_sources")
async def get_vat_ruta_sources(request: Request, ctx: RouteContext, ruta: str) -> Response:
  """The lines the figure sums, in ledger order: the same accounts, the same period and the same entries left out. `next_cursor` is
  "<entry date>|<voucher number>|<entry id>|<line id>" of the last line when more follow."""
  key = ruta if ruta.startswith("ruta") else f"ruta{ruta}"
  accounts = await _accounts_of_ruta(ctx, key)
  if not accounts:
    return plain_error(f"Ruta {ruta} har inga underliggande konton", 404)
  period = await _drill_down_period(request, ctx)
  if isinstance(period, JSONResponse):
    return period
  cursor = search_param(request, "cursor")
  after = _source_position(cursor) if cursor else ()
  if after is None:
    return plain_error("Invalid cursor", 400)
  try:
    # One line more than the page, to know whether another follows.
    rows = await get_vat_ruta_source_lines(
      ctx.session, ctx.company_id, *period, accounts, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS, *after, limit=_PAGE_LIMIT + 1
    )
  except DBAPIError as error:
    raise db_error(error, "Failed to fetch VAT source lines") from error
  page = rows[:_PAGE_LIMIT]
  last = page[-1] if len(rows) > _PAGE_LIMIT else None
  next_cursor = f"{last['entry_date']}|{last['voucher_number']}|{last['journal_entry_id']}|{last['line_id']}" if last else None
  return data_response({"ruta": key, "lines": [_source_line(row) for row in page], "next_cursor": next_cursor})


async def _accounts_of_ruta(ctx: RouteContext, key: str) -> list[str]:
  """The company's effective mapping inverted: an account with a treatment of its own leaves its BAS ruta for the treatment's."""
  own = await fetch_dynamic_vat_accounts(ctx.session, ctx.company_id)
  accounts = [account for account, mapping in vat_declaration.ACCOUNT_RUTA.items() if mapping["box"] == key and account not in own["explicitAccounts"]]
  return accounts + [account for account, mapping in own["mappingByAccount"].items() if mapping["box"] == key]


async def _drill_down_period(request: Request, ctx: RouteContext) -> tuple[date, date] | JSONResponse:
  """The declaration's own period resolution, so the lines never span another period than the figure; a räkenskapsår given alone is
  read by its bounds."""
  period_type, year_text, number_text = (search_param(request, name) for name in ("periodType", "year", "period"))
  fiscal_period_id = search_param(request, "fiscal_period_id")
  if period_type and year_text and number_text:
    if period_type not in _LAST_PERIOD:
      return plain_error("Invalid periodType", 400)
    year, number = js_parse_int(year_text), js_parse_int(number_text)
    if year is None or number is None:
      return plain_error("Invalid period", 400)
    dates = await vat_declaration.resolve_period_dates(ctx.session, ctx.company_id, period_type, year, number, fiscal_period_id)
    return date.fromisoformat(dates["start"]), date.fromisoformat(dates["end"])
  if fiscal_period_id:
    period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, fiscal_period_id)
    if period is None:
      return plain_error("Period saknas", 404)
    return date.fromisoformat(str(period["period_start"])), date.fromisoformat(str(period["period_end"]))
  return plain_error("periodType/year/period or fiscal_period_id is required", 400)


def _source_position(cursor: str) -> tuple[date, int] | tuple[date, int, UUID, UUID] | None:
  """A two-part cursor, handed out before the ids were added, resumes after its whole date and voucher number."""
  day, *rest = cursor.split("|")
  voucher = js_parse_int(rest[0]) if rest else None
  if len(rest) not in (1, 3) or voucher is None or not is_iso_date_shaped(day) or not all(_CURSOR_ID.fullmatch(part) for part in rest[1:]):
    return None
  after = date.fromisoformat(day), voucher
  return (*after, UUID(rest[1]), UUID(rest[2])) if len(rest) == 3 else after


def _source_line(row: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "journal_entry_id": row["journal_entry_id"],
    "voucher_number": row["voucher_number"],
    "voucher_series": row["voucher_series"] or "A",
    "date": row["entry_date"],
    "description": row["description"] or "",
    "debit": js_round2(row["debit_amount"] or 0),
    "credit": js_round2(row["credit_amount"] or 0),
  }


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
    found = await rc_basis_gaps.find_rc_basis_gaps(ctx.session, ctx.company_id, asked.type, year, number, fiscal_period_id=asked.fiscal_period_id)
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
