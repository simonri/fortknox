"""GET /audit-trail: the active company's audit log, paginated (port of src/app/api/audit-trail/route.ts).

The audit log is written exclusively by SECURITY DEFINER triggers (write_audit_log); this endpoint is read-only.
"""

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.audit.schemas import AuditTrailQuery
from api.bookkeeping.service import AuditLogFilters, get_audit_log
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query

router = APIRouter(tags=["audit"])


@router.get("/audit-trail", summary="Audit trail", response_model=None)
@with_route_context("audit_trail.list")
async def list_audit_trail(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, AuditTrailQuery, log=ctx.log, operation="audit_trail.list")
  except ValidationFailed as failed:
    return failed.response
  rows, count = await get_audit_log(
    ctx.session,
    ctx.company_id,
    AuditLogFilters(
      action=query.action,
      table_name=query.table_name,
      record_id=query.record_id,
      from_date=query.from_date,
      to_date=query.to_date,
      page=query.page,
      page_size=query.page_size,
    ),
  )
  return JSONResponse(jsonable_encoder({"data": rows, "count": count}))
