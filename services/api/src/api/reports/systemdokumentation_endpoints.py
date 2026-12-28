"""The systemdokumentation (port of src/app/api/reports/systemdokumentation/route.ts), registered on the reports router:

GET /reports/systemdokumentation     ?period_id&format=json|pdf
"""

from typing import Annotated, Literal

from fastapi import Request
from starlette.responses import Response

from api.common.file_response import file_response
from api.common.http import private_no_store
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import ZodModel, ZString, uuid
from api.reports import archive_endpoints, systemdokumentation
from api.reports import service as reports
from api.reports.endpoints import data_response, refused, router
from api.reports.systemdokumentation_pdf import render_systemdokumentation_pdf
from api.reports.xlsx_export import export_filename

__all__ = ["router"]


class SystemdokumentationQuerySchema(ZodModel):
  period_id: Annotated[ZString, uuid()]
  format: Literal["json", "pdf"] = "json"


@router.get("/reports/systemdokumentation", summary="The systemdokumentation of a räkenskapsår (BFNAR 2013:2 kap. 9)", response_model=None)
@with_route_context("report.systemdokumentation")
async def get_systemdokumentation(request: Request, ctx: RouteContext) -> Response:
  """Generated from the company's configuration as it is now."""
  try:
    query = validate_query(request.query_params, SystemdokumentationQuerySchema, log=ctx.log, operation="report.systemdokumentation")
  except ValidationFailed as failed:
    return failed.response
  try:
    await archive_endpoints.record_running_release()
    report = await systemdokumentation.generate_systemdokumentation(ctx.session, ctx.company_id, query.period_id, app_version=reports.current_app_version())
    if report is None:
      return refused(ctx, "FISCAL_PERIOD_NOT_FOUND")
    if query.format == "json":
      return private_no_store(data_response(report))
    filename = export_filename("systemdokumentation", report["company"]["name"] or "foretag", report["period"]["end"], "pdf")
    return private_no_store(file_response(await render_systemdokumentation_pdf(report), filename=filename, content_type="application/pdf"))
  except Exception as error:
    # The message stays here: it can carry table names and SQL.
    ctx.log.error("systemdokumentation generation failed", error=str(error), periodId=query.period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "REPORT_GENERATION_FAILED")
