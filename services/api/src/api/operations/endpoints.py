"""Polling a long-running operation of the public API (port of src/app/api/v1/operations/[id]/route.ts).

GET /v1/operations/{id} (also /api/v1/...)   the operation's status, progress, result and error. Polling is the completion signal:
                                             `webhook_event: operation.completed` is a reserved name, not a deliverable webhook.

The URL names no company, so the handler takes it from the operation and runs the v1 wrapper's company gate on it, as a
/companies/{companyId}/ URL gets. The handler runs behind public_api's withApiV1 port.
"""

from typing import Any, Final
from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.common.invariants.uuid import is_uuid
from api.public_v1 import service as public_v1

router = APIRouter(tags=["operations"])

POLL_OPERATION: Final = "operations.get"

POLL_ENDPOINT: Final[dict[str, Any]] = {
  "operation": POLL_OPERATION,
  "method": "GET",
  "path": "/api/v1/operations/:id",
  "summary": "Poll a long-running operation by id.",
  "description": (
    "Returns the current snapshot of a v1 async operation: status (queued / running / succeeded / failed / cancelled), progress (jsonb, free-form), "  # noqa: ISC002
    "result (on success), and error (on failure). The operation_id is returned by the POST endpoints that initiate async work (period close, year-end, "  # noqa: ISC002
    "currency revaluation, SIE import)."
  ),
  "useWhen": (
    "You started an async operation and need to know whether it has finished. Poll every 5-30 seconds until a terminal status. (The 202 response names "  # noqa: ISC002
    "`operation.completed` in webhook_event as the eventual push signal, but that webhook event is not deliverable yet: polling is the only supported "  # noqa: ISC002
    "completion signal today.)"
  ),
  "doNotUseFor": (
    "Fetching the resource the operation produced: once status=succeeded, read the result field or call the resource-specific GET endpoint. Cancelling "  # noqa: ISC002
    "a running operation (no cancel endpoint exists in v1)."
  ),
  "pitfalls": [
    "Terminal statuses (`succeeded`, `failed`, `cancelled`) are final; the row never transitions out of them.",
    (
      "progress is free-form jsonb; agents should treat it as opaque except for the documented fields `phase` (string), `current` / `total` "  # noqa: ISC002
      "(numbers for percent calculation)."
    ),
    "started_at is null while status=queued (the work has not begun yet); completed_at is null until a terminal status is reached.",
    (
      "An operation still `running` 15 minutes after started_at has lost the request that ran it: it is reported as `failed` with error.code "  # noqa: ISC002
      "`OPERATION_ABANDONED`. The work may be partly or fully done, so read the resource it was changing before starting it again."
    ),
  ],
  "example": {
    "response": {
      "data": {
        "operation_id": "0e9c-…",
        "type": "fiscal_periods.year_end",
        "status": "succeeded",
        "progress": {"phase": "committed", "current": 142, "total": 142},
        "result": {"journal_entries_created": 4, "opening_balances_set": 138},
        "error": None,
        "started_at": "2026-05-12T10:01:23Z",
        "completed_at": "2026-05-12T10:01:48Z",
        "poll_url": "/api/v1/operations/0e9c-…",
        "webhook_event": "operation.completed",
      },
      "meta": {"request_id": "req_…", "api_version": "2026-05-12"},
    }
  },
  "scope": "operations:read",
  "risk": "low",
  "idempotent": True,
  "reversible": False,
  "dryRunSupported": False,
}
"""The v1 registry entry (registerEndpoint) for public_api's OpenAPI document."""

_NOT_FOUND_DETAILS: Final = {"resource": "operation"}


async def poll_operation(ctx: public_v1.V1RouteContext, id: str) -> Response:  # noqa: A002 (the v1 path parameter)
  """The operation as it stands now. An unknown id, another tenant's operation and a company outside the key's allowlist answer the
  same 404, so an id cannot be probed for."""
  if not is_uuid(id):
    return await public_v1.v1_error_response_from_code(
      "VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "id", "message": "Operation id must be a UUID."}
    )
  operation_id = UUID(id)
  try:
    async with ctx.session.begin_nested():
      company_id = (await ctx.session.execute(text("SELECT company_id FROM operations WHERE id = :id"), {"id": operation_id})).scalar_one_or_none()
  except SQLAlchemyError as error:
    ctx.log.error("operations.get fetch failed", error, {"operationId": id})  # noqa: TRY400 (the ported logger)
    return await public_v1.v1_error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id)
  if company_id is None:
    return await _not_found(ctx)
  denied = await ctx.check_company_access(company_id, not_found_details=_NOT_FOUND_DETAILS)
  if denied is not None:
    return denied

  stored = await public_v1.get_operation(ctx.session, operation_id, company_id)
  if stored is None:
    return await _not_found(ctx)
  # An operation whose request was killed is answered as failed (OPERATION_ABANDONED), not as running forever.
  row = await public_v1.fail_abandoned_operation(ctx.session, stored, ctx.log)
  return public_v1.ok(
    {
      "operation_id": row["id"],
      "type": row["operation_type"],
      "status": row["status"],
      "progress": row["progress"],
      "result": row["result"],
      "error": row["error"],
      "started_at": row["started_at"],
      "completed_at": row["completed_at"],
      "poll_url": f"/api/v1/operations/{row['id']}",
      "webhook_event": "operation.completed",
    },
    request_id=ctx.request_id,
  )


async def _not_found(ctx: public_v1.V1RouteContext) -> Response:
  return await public_v1.v1_error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, details=_NOT_FOUND_DETAILS)


@router.get("/v1/operations/{id}", summary="Poll a long-running operation by id.", response_model=None)
async def get_operation(request: Request, id: str) -> Response:  # noqa: A002 (the v1 path parameter)
  return await public_v1.run_v1(request, POLL_OPERATION, poll_operation, id=id)


api_v1_alias = APIRouter(tags=["operations"])
"""The same v1 route at /api/v1 (PLAN section 1, decision 4), out of the schema: one operation per endpoint."""
api_v1_alias.add_api_route("/api/v1/operations/{id}", get_operation, methods=["GET"], include_in_schema=False, response_model=None)
