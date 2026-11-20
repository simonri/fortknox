"""The salary-run ledger routes: correct (port of src/app/api/salary/runs/[id]/correct/route.ts); book, preview and
calculate register here as they land. They keep the dashboard's legacy `{ error }` messages and status codes."""

from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.service import bookkeeping_error_response
from api.common.error_messages import get_error_message
from api.common.route_context import RouteContext, with_route_context
from api.salary.correct_run import correct_salary_run
from api.salary.payment_endpoints import js_json
from api.salary.router import router

NOT_BOOKED_MESSAGE = "Kan bara korrigera bokförda lönekörningar"
PERIOD_CONFLICT_MESSAGE = "Det finns redan en aktiv lönekörning för denna period. Ta bort den först."


@router.post("/salary/runs/{run_id}/correct", summary="Create a correction run for a booked salary run", response_model=None)
@with_route_context("salary.run.correct", require_write=True)
async def correct_run(ctx: RouteContext, run_id: str) -> Response:
  """Rättelse (BFL 5 kap 5 §): storno the original's entries, mark it corrected and create a draft correction run
  for the same period (lib: api.salary.correct_run)."""
  result = await correct_salary_run(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, run_id=run_id)
  if not result.ok:
    code = result.code
    if code in ("SALARY_RUN_NOT_FOUND", "SALARY_RUN_CORRECT_NOT_BOOKED"):
      return JSONResponse({"error": NOT_BOOKED_MESSAGE}, status_code=400)
    if code == "SALARY_RUN_ALREADY_CORRECTED":
      # An already-corrected run never passed the legacy status='booked' filter; only the insert conflict is a 409.
      if result.details.get("reason") == "status_corrected":
        return JSONResponse({"error": NOT_BOOKED_MESSAGE}, status_code=400)
      return JSONResponse({"error": PERIOD_CONFLICT_MESSAGE}, status_code=409)
    if code == "DB_ERROR":
      if result.stage == "load_run":
        return JSONResponse({"error": NOT_BOOKED_MESSAGE}, status_code=400)
      return JSONResponse({"error": get_error_message(result.error)}, status_code=500)
    # REVERSAL_FAILED
    typed = bookkeeping_error_response(result.error)
    if typed is not None:
      return typed
    return JSONResponse({"error": get_error_message(result.error, context="salary")}, status_code=500)

  for warning in result.warnings:
    ctx.log.warning("salary run correction warning", salaryRunId=run_id, message=warning)
  return js_json(
    {
      "data": result.correction_run,
      "message": "Korrigeringskörning skapad. Originalverifikationer har makulerats (storno). Redigera och beräkna om den nya körningen.",
      "reversed_entry_count": len(result.reversed_entry_ids),
    },
    201,
  )
