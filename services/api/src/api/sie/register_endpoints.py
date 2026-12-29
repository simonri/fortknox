"""The register import history's routes (ports of src/app/api/import/registers/**, import_export.api.01):

GET    /import/registers                  the company's customer, supplier and article imports, newest first
DELETE /import/registers/{run_id}/undo    undo one of them
"""

import time

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.accounts.ops import attempt
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.parties.rows import json_rows
from api.sie import register_undo
from api.sie.endpoints import router

# The history shows the latest runs; older ones stay in the table.
_LIST_LIMIT = 20
# The draft sync after an undo starts nothing new past this, so the answer goes out: a second undo is refused.
_DRAFT_SYNC_END_SECONDS = 290


def now() -> float:
  return time.time()


@router.get("/import/registers", summary="List register imports", response_model=None)
@with_route_context("register_import.list")
async def list_register_imports(request: Request, ctx: RouteContext) -> Response:
  """The latest 20 imports, with how many rows each created and updated, and the report of an undone one."""
  found = await attempt(
    ctx.session,
    "SELECT id, kind, created_count, updated_count, created_at, undone_at, undo_result FROM register_import_runs "
    + "WHERE company_id = :c ORDER BY created_at DESC LIMIT :limit",
    {"c": ctx.company_id, "limit": _LIST_LIMIT},
  )
  if found.error is not None:
    ctx.log.error("register import list failed", error=str(found.error))
    return error_response_from_code("REG_IMPORT_LIST_FAILED", ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": json_rows(found)})


@router.delete("/import/registers/{run_id}/undo", summary="Undo a register import", response_model=None)
@with_route_context("register_import.undo", require_write=True)
async def undo_register_import(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """Deletes the rows the import created that nothing uses yet, puts back the fields it changed, and reports the rows it
  kept with the reason. Any member who may write may undo, as they may import."""
  started_at = now()
  if not is_uuid(run_id):
    return error_response_from_code("REG_IMPORT_UNDO_INVALID_ID", ctx.log, request_id=ctx.request_id)
  log = ctx.log.bind(registerImportRunId=run_id)
  outcome = await register_undo.undo_register_import(ctx.session, ctx.company_id, run_id, ctx.user.id, draft_sync_deadline=started_at + _DRAFT_SYNC_END_SECONDS)
  if outcome.code is not None or outcome.result is None:
    if outcome.error is not None:
      log.error("register import undo refused or failed", error=str(outcome.error))
    return error_response_from_code(outcome.code or "REG_IMPORT_UNDO_FAILED", log, request_id=ctx.request_id)
  if outcome.drafts_not_synced:
    # Their open drafts keep the header the import gave them.
    log.warning("register import undone, but the draft VAT sync ran out of time", customersNotSynced=list(outcome.drafts_not_synced))
  log.info("register import undone", deleted=outcome.result["deleted"], kept=len(outcome.result["kept"]))
  return JSONResponse({"data": outcome.result})
