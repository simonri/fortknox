"""What the three register export routes share (src/app/api/export/{customers,suppliers,articles}/route.ts): the
company name for the filename, the build through import_export's register export, and the download response."""

from typing import Any, Literal

from starlette.responses import Response

from api.common.dates import today_iso_utc
from api.common.route_context import RouteContext
from api.parties.rows import select_rows
from api.sie import service as register


async def register_export(ctx: RouteContext, *, sheet: dict[str, Any], fmt: Literal["xlsx", "csv"], slug: str) -> dict[str, Any]:
  """buildRegisterExport([sheet], {format, slug, companyName, date: todayIso()}). The company name read is
  best-effort, as the TS ignored its error (`companyRow?.company_name ?? ''`)."""
  company = await select_rows(ctx.session, "company_settings", {"company_id": ctx.company_id}, columns="company_name")
  # .single(): anything but exactly one row reads as no row.
  company_name = (company.rows[0]["company_name"] if company.error is None and len(company.rows) == 1 else None) or ""
  return register.build_register_export([sheet], export_format=fmt, slug=slug, company_name=company_name, date=today_iso_utc())


def export_response(built: dict[str, Any]) -> Response:
  return Response(
    content=built["buffer"],
    headers={
      "Content-Type": built["content_type"],
      "Content-Disposition": f'attachment; filename="{built["filename"]}"',
      "Cache-Control": "no-store",
    },
  )
