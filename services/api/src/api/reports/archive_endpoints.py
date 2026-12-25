"""The räkenskapsinformation routes (ports of src/app/api/reports/{behandlingshistorik,bokslutsbilagor,full-archive}/route.ts),
registered on the reports router:

GET /reports/behandlingshistorik   ?period_id, ?from_date, ?to_date, ?category, ?format=json|csv|xlsx|pdf
GET /reports/bokslutsbilagor       ?period_id, ?format=json|pdf
GET /reports/full-archive          ?scope=period|all, ?period_id, ?estimate=1, ?include_documents=false; owners and admins only
"""

from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.periods import BehandlingshistorikQuerySchema
from api.common.dates import today_iso_stockholm
from api.common.file_response import StreamedBodyHooks, file_response, streamed_body
from api.common.http import private_no_store
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import OMIT, ZodModel, ZString, uuid
from api.reports import behandlingshistorik, bokslutsbilagor, full_archive_export
from api.reports import service as reports
from api.reports.date_range import DateRangeError, parse_report_date_range
from api.reports.endpoints import data_response, plain_error, refused, router, search_param
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import slugify_company_name

__all__ = ["router"]

PDF_EVENT_LIMIT = 4000
"""The PDF lays out every event: beyond this many it approaches the request's time limit, and the year is served as CSV or xlsx."""

NO_STORE = "private, no-store"
ARCHIVE_ROLES = ["owner", "admin"]


class BokslutsbilagorQuerySchema(ZodModel):
  period_id: Annotated[ZString, uuid()]
  format: Literal["json", "pdf"] = "json"


@router.get("/reports/behandlingshistorik", summary="The behandlingshistorik of a fiscal period, or of a range inside it", response_model=None)
@with_route_context("report.behandlingshistorik")
async def get_behandlingshistorik(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, BehandlingshistorikQuerySchema, log=ctx.log, operation="report.behandlingshistorik")
  except ValidationFailed as failed:
    return failed.response
  from_date, to_date, category = (None if value is OMIT else value for value in (query.from_date, query.to_date, query.category))
  if from_date or to_date:
    period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, query.period_id)
    if period is None:
      return refused(ctx, "FISCAL_PERIOD_NOT_FOUND")
    try:
      parse_report_date_range(request.query_params, period)
    except DateRangeError as error:
      return plain_error(str(error), 400)
  try:
    await record_running_release()
    report = await behandlingshistorik.generate_behandlingshistorik(
      ctx.session,
      ctx.company_id,
      period_id=query.period_id,
      from_date=from_date,
      to_date=to_date,
      categories=[category] if category else None,
      app_version=reports.current_app_version(),
    )
    if report is None:
      return refused(ctx, "FISCAL_PERIOD_NOT_FOUND")
    if query.format == "json":
      return private_no_store(data_response(report))
    if query.format == "pdf":
      if report["total_events"] > PDF_EVENT_LIMIT:
        return refused(ctx, "REPORT_PDF_TOO_LARGE")
      day = report["period"]["end"] if report["mode"] == "fiscal_year" else report["range"]["to"]
      filename = _pdf_filename("behandlingshistorik", report["company"]["name"], day)
      pdf = await behandlingshistorik.render_behandlingshistorik_pdf(report)
      return file_response(pdf, filename=filename, content_type="application/pdf", cache_control=NO_STORE)
    file = await behandlingshistorik.build_behandlingshistorik_export(report, query.format)
    return file_response(file.buffer, filename=file.filename, content_type=file.content_type, cache_control=NO_STORE)
  except Exception as error:
    # Logged only: the message can carry SQL and table names.
    ctx.log.error("behandlingshistorik generation failed", error=str(error), periodId=query.period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "REPORT_GENERATION_FAILED")


@router.get("/reports/bokslutsbilagor", summary="The bokslutsbilagor of a räkenskapsår", response_model=None)
@with_route_context("report.bokslutsbilagor", require_complete_ledger=True)
async def get_bokslutsbilagor(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, BokslutsbilagorQuerySchema, log=ctx.log, operation="report.bokslutsbilagor")
  except ValidationFailed as failed:
    return failed.response
  try:
    report = await bokslutsbilagor.generate_bokslutsbilagor(
      ctx.session,
      ctx.company_id,
      query.period_id,
      user_id=ctx.user.id,
      resolve_user_labels=lambda ids: behandlingshistorik.resolve_user_labels_from_profiles(ctx.session, ids, ctx.company_id),
      app_version=reports.current_app_version(),
    )
    if report is None:
      return refused(ctx, "FISCAL_PERIOD_NOT_FOUND")
    if query.format == "json":
      return private_no_store(data_response(report))
    filename = _pdf_filename("bokslutsbilagor", report["company"]["name"], report["period"]["end"])
    pdf = await bokslutsbilagor.render_bokslutsbilagor_pdf(report)
    return file_response(pdf, filename=filename, content_type="application/pdf", cache_control=NO_STORE)
  except Exception as error:
    ctx.log.error("bokslutsbilagor generation failed", error=str(error), periodId=query.period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "REPORT_GENERATION_FAILED")


@router.get("/reports/full-archive", summary="The complete archive of a period or of the company as a zip, or its size", response_model=None)
@with_route_context("report.full_archive")
async def get_full_archive(request: Request, ctx: RouteContext) -> Response:
  given_scope, period_id = search_param(request, "scope"), search_param(request, "period_id")
  include_documents = search_param(request, "include_documents") != "false"
  # A bare period_id is that period's archive.
  scope: full_archive_export.ArchiveScope = "period" if given_scope == "period" or (not given_scope and period_id) else "all"
  if scope == "period" and not period_id:
    return private_no_store(plain_error("period_id is required when scope=period", 400))

  who = {"userId": str(ctx.user.id), "companyId": str(ctx.company_id)}
  # The archive holds the delivery evidence of every sender, so the role is read again and not taken from the resolution.
  try:
    role = await ReportRepository(ctx.session).member_role(ctx.company_id, ctx.user.id)
  except Exception as error:
    ctx.log.error("failed to authorize full archive export", error=str(error), **who)  # noqa: TRY400 - log.error, as the TS logged it
    return private_no_store(refused(ctx, "INTERNAL_ERROR"))
  if role not in ARCHIVE_ROLES:
    ctx.log.warning("full archive access denied", role=role, **who)
    return private_no_store(refused(ctx, "FORBIDDEN", details={"required_roles": ARCHIVE_ROLES}))

  scoped_period = period_id if scope == "period" else None
  if search_param(request, "estimate") == "1":
    try:
      estimate = await full_archive_export.estimate_archive_size(ctx.session, ctx.company_id, scope, scoped_period)
    except Exception as error:
      ctx.log.error("full archive estimate failed", error=str(error), scope=scope, **who)  # noqa: TRY400 - log.error, as the TS logged it
      return private_no_store(refused(ctx, "INTERNAL_ERROR"))
    return private_no_store(JSONResponse({"data": asdict(estimate)}))

  day = today_iso_stockholm().replace("-", "")
  filename = f"arkiv_{period_id}.zip" if scope == "period" else f"arkiv_full_{ctx.company_id}_{day}.zip"
  context: dict[str, Any] = {**who, "scope": scope, "includeDocuments": include_documents, "filename": filename}
  # Streamed as it is written: memory holds a few files, never the archive, and a failure after the headers can only cut the
  # download off, so it is logged here.
  archive = full_archive_export.stream_full_archive(ctx.company_id, scope=scope, period_id=scoped_period, include_documents=include_documents)
  hooks = StreamedBodyHooks(
    on_end=lambda size: ctx.log.info("full archive generated", **context, sizeBytes=size),
    on_error=lambda error, sent: ctx.log.error("full archive generation failed", **context, error=str(error), bytesSent=sent),
    on_cancel=lambda sent: ctx.log.info("full archive download cancelled", **context, bytesSent=sent),
  )
  return file_response(streamed_body(archive, hooks), filename=filename, content_type="application/zip", cache_control=NO_STORE)


async def record_running_release() -> None:
  """Date the running build in app_releases (p. 9.16: program versions); a no-op once recorded."""
  try:
    await reports.record_app_release(reports.current_app_version())
  except PortStub:
    pass


def _pdf_filename(report: str, company_name: str, day: str) -> str:
  return f"{report}-{slugify_company_name(company_name)}-{day.replace('-', '')}.pdf"
