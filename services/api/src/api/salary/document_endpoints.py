"""The salary run's documents: the Lönesammanställning PDF (port of src/app/api/salary/runs/[id]/underlag/pdf/
route.ts); the payslip PDFs and the payslip send register here as they land."""

from starlette.responses import Response

from api.common.content_disposition import content_disposition
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.salary.router import router
from api.salary.run_underlag import build_salary_run_underlag, render_run_underlag_pdf, salary_run_underlag_file_name


@router.get("/salary/runs/{run_id}/underlag/pdf", summary="The booked salary run's bokföringsunderlag as a PDF", response_model=None)
@with_route_context("salary.run.underlag.pdf")
async def get_run_underlag_pdf(ctx: RouteContext, run_id: str) -> Response:
  """Lönesammanställning: per-employee figures plus the posted verifikat. Read-only; booked and corrected runs."""
  result = await build_salary_run_underlag(ctx.session, ctx.company_id, run_id)
  if not result["ok"]:
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id)
  pdf = await render_run_underlag_pdf(result["data"])
  return Response(
    pdf,
    headers={"Content-Type": "application/pdf", "Content-Disposition": content_disposition("inline", salary_run_underlag_file_name(result["data"]))},
  )
