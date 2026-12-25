"""The AGI XML download for a run (port of src/app/api/salary/runs/[id]/agi/xml/route.ts). The file is
räkenskapsinformation per BFL 7 kap (7-year retention)."""

import re

from starlette.responses import Response

from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.salary.agi.generate_declaration import generate_agi_declaration
from api.salary.router import router


@router.get("/salary/runs/{run_id}/agi/xml", summary="AGI arbetsgivardeklaration XML for a salary run", response_model=None)
@with_route_context("salary.run.agi.xml")
async def get_agi_xml(ctx: RouteContext, run_id: str) -> Response:
  """Generates (and stores, correction-aware) the run's arbetsgivardeklaration and answers it as a download. FK570
  stays constant per employee; corrections resubmit with the same number (agi-filing.md)."""
  result = await generate_agi_declaration(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    user_email=ctx.user.email or None,
    salary_run_id=run_id,
    log=ctx.log,
    request_id=ctx.request_id,
  )
  if not result.ok:
    details = UNDEFINED if result.details is None else result.details
    return error_response_from_code(result.code or "INTERNAL_ERROR", ctx.log, request_id=ctx.request_id, details=details, status=result.status)
  # Header-injection defence (OWASP V3.2/V4): the org number is user-editable.
  safe_org = re.sub(r"[^0-9A-Za-z-]", "", result.org_number)
  safe_period = re.sub(r"[^0-9]", "", f"{result.period_year}{result.period_month:02d}")
  return file_response(result.xml, filename=f"AGI_{safe_org}_{safe_period}.xml", content_type="application/xml; charset=utf-8")
