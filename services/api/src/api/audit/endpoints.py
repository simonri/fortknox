"""GET /audit-trail: the active company's audit log, paginated (port of src/app/api/audit-trail/route.ts).

The audit log is written exclusively by SECURITY DEFINER triggers (write_audit_log); this endpoint is read-only.
"""

from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.audit.schemas import AuditTrailQuery
from api.auth.dependencies import CurrentUser
from api.bookkeeping.service import AuditLogFilters, get_audit_log
from api.common.errors import error_response
from api.common.validate import QueryValidationFailed, validate_query
from api.companies.service import require_company_id
from api.logging import Logger
from api.postgres import DBSession
from api.users.service import user_service

router = APIRouter(tags=["audit"])

log: Logger = structlog.get_logger("audit_trail.list")


@router.get("/audit-trail", summary="Audit trail", response_model=None)
async def list_audit_trail(request: Request, user_info: CurrentUser, session: DBSession) -> JSONResponse | dict[str, Any]:
  try:
    query = validate_query(request.query_params, AuditTrailQuery, operation="audit_trail.list")
  except QueryValidationFailed as failed:
    return failed.response

  try:
    user = await user_service.get_or_create_by_sub(session, user_info.sub, user_info.email)
    company_id = await require_company_id(session, user.id)
    rows, count = await get_audit_log(
      session,
      company_id,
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
  except Exception as e:
    return error_response(e, log, request_id=request.headers.get("x-request-id"))
  return {"data": rows, "count": count}
