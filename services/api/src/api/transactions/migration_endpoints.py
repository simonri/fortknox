"""Bank rows from before the company's SIE migration (ports of src/app/api/transactions/migration-coverage/route.ts and
src/app/api/transactions/previous-system/route.ts, banking.api.10, ported early by banking.delta.01):

  GET  /transactions/migration-coverage   which open rows carry the "från perioden före din migrering" marker
  GET  /transactions/previous-system      how many rows the previous system booked, for Transaktioner's attention line
  POST /transactions/previous-system      mark them with the ignore flag

The rules live in api.transactions.migration_coverage and .previous_system_rows.
"""

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas._shared import IsoDate
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, zod_output
from api.invoices import service as invoices
from api.transactions.endpoints import router as transactions_router
from api.transactions.migration_coverage import fetch_migration_coverage_end, fetch_open_pre_migration_rows
from api.transactions.previous_system_rows import find_previous_system_rows, mark_previous_system_rows

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router


class MarkPreviousSystemRowsSchema(ZodModel):
  # The cut-off the attention line named: the day the person confirmed.
  cutoff: IsoDate


@router.get("/transactions/migration-coverage", summary="Open rows the imported bookkeeping already explains", response_model=None)
@with_route_context("transaction.migration_coverage")
async def migration_coverage(ctx: RouteContext) -> Response:
  """The open rows dated on or before the end of the imported bookkeeping that the ledger already explains: one to
  four posted vouchers with no bank link whose bank legs add up to the row to the öre within ±7 days (crm#1239).

  The marker tells the user to match the row instead of booking it, so it may only appear where there is something to
  match. The answer comes from the detector the booking doors refuse a double booking with. Read-only and advisory: the
  detector fails open (no ids), and the booking doors keep their own guard."""
  coverage_end = await fetch_migration_coverage_end(ctx.session, ctx.company_id)
  if not coverage_end:
    return JSONResponse({"data": {"coverage_end": None, "explained_ids": []}})

  explained_ids: list[str] = []
  for group in await fetch_open_pre_migration_rows(ctx.session, ctx.company_id, coverage_end):
    sets = await invoices.detect_explaining_voucher_sets(
      ctx.session, {"companyId": str(ctx.company_id), "bankAccountNumber": group.scan_account, "transactions": group.rows}
    )
    explained_ids.extend(sets)
  return JSONResponse({"data": {"coverage_end": coverage_end, "explained_ids": explained_ids}})


@router.get("/transactions/previous-system", summary="Count the rows the previous system already booked", response_model=None)
@with_route_context("transaction.previous_system_rows")
async def previous_system_rows(ctx: RouteContext) -> Response:
  """How many open rows lie on or before the last day the SIE import covers, linked to nothing (crm#1954)."""
  found = await find_previous_system_rows(ctx.session, ctx.company_id)
  return JSONResponse({"data": {"cutoff": found.cutoff, "count": len(found.ids), "first_date": found.first_date, "last_date": found.last_date}})


@router.post("/transactions/previous-system", summary="Mark the rows the previous system already booked", response_model=None)
@with_route_context("transaction.previous_system_rows_mark", require_write=True)
async def mark_previous_system(request: Request, ctx: RouteContext) -> Response:
  """Set the ignore flag on those rows, given the cut-off the person saw: one that has moved since (an import undone or
  replaced) writes nothing and answers 409."""
  try:
    body = zod_output(await validate_body(request, MarkPreviousSystemRowsSchema))
  except ValidationFailed as failed:
    return failed.response

  outcome = await mark_previous_system_rows(ctx.session, ctx.company_id, str(body["cutoff"]))
  if not outcome.ok:
    message_sv, message_en = (
      ("Det finns ingen slutförd SIE-import längre. Ladda om sidan.", "There is no completed SIE import any more. Reload the page.")
      if outcome.reason == "no_import"
      else (
        "Importen har ändrats sedan sidan laddades. Ladda om sidan och försök igen.",
        "The import has changed since the page loaded. Reload the page and try again.",
      )
    )
    return error_response_from_code(
      "CONFLICT",
      ctx.log,
      request_id=ctx.request_id,
      details={"reason": outcome.reason, "cutoff": outcome.cutoff},
      message_sv=message_sv,
      message_en=message_en,
    )

  ctx.log.info("bank rows marked as booked in the previous system", cutoff=outcome.cutoff, count=len(outcome.transaction_ids))
  return JSONResponse({"data": {"cutoff": outcome.cutoff, "transaction_ids": outcome.transaction_ids}})
