"""GET /events: cursor-based polling of event_log for external automation platforms (n8n, Make, Zapier); port of
src/app/api/events/route.ts.

Query: `after` (events with sequence > after), `types` (comma-separated filter), `limit` (default 50, cap 100).

Dual auth, a deliberate with_route_context opt-out (the wrapper is session-only and cannot express the API-key branch):

- a `gnubok_sk_` bearer key: validated (401/429 on the canonical envelope), then the `events:read` scope (declared from
  day one as "Polla händelseloggen (event_log) som webhook-fallback"), then the key's BOUND company (least privilege:
  never the user's active company), re-checked against a current membership of a non-archived company on every call,
  since offboarding a user does not revoke their keys. A test key serves its own company and is labelled with
  X-Gnubok-Mode: test (the endpoint has no write path to simulate);
- a session: the user's active company.
"""

from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from api.auth import service as auth_service
from api.auth.schemas import UserInfo
from api.common.api_schemas.periods import EventsQuerySchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import authenticate_session_user, request_user, unauthorized_response
from api.common.validate import ValidationFailed, validate_query
from api.companies import service as companies_service
from api.logging import Logger
from api.postgres import DBSession
from api.webhooks.handler import minimise_payload
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from starlette.responses import Response

router = APIRouter(tags=["events"])

log: Logger = structlog.get_logger("api/events")

REQUIRED_SCOPE = "events:read"
"""The scope that gates this endpoint (a legacy null-scope key's default read scopes do not include it)."""

MODE_HEADER = "X-Gnubok-Mode"
"""Response header mirroring the v1 wrapper, so integrators can see the key mode."""


def minimise_event_data(value: Any) -> Any:
  """The stored payload through the webhook fan-out's minimisation, so the pull surface never hands out more than the
  push surface for the same event (GDPR Art.5(1)(c))."""
  if not value or not isinstance(value, dict):
    return value
  return minimise_payload(value)


def postgres_json_timestamptz(value: datetime) -> str:
  """A timestamptz as PostgREST's JSON carried it (Postgres to_json in a UTC session): ISO 8601 with a 'T', the fraction
  without trailing zeros (none when whole seconds), and a '+00:00' offset."""
  utc = value.astimezone(UTC)
  fraction = f".{utc.microsecond:06d}".rstrip("0").rstrip(".")
  return f"{utc:%Y-%m-%dT%H:%M:%S}{fraction}+00:00"


def _reason(error: Exception) -> Any:
  message = get_error_message(error)
  return None if message is UNDEFINED else message


@router.get("/events", summary="Poll the event log", response_model=None)
async def list_events(request: Request, session: DBSession, route_user: Annotated[UserInfo | None, Depends(request_user)]) -> Response:
  key_company_id = None
  key_mode = "live"

  token = auth_service.extract_bearer_token(request.headers.get("authorization"))
  if token is not None and token.startswith("gnubok_sk_"):
    validated = await auth_service.validate_api_key(session, token)
    if isinstance(validated, auth_service.ApiKeyRefused):
      # 401 (bad, unknown or refresh token) or 429 (rate limit), on the canonical envelope as v1 does.
      return error_response_from_code("RATE_LIMITED" if validated.status == 429 else "UNAUTHORIZED", log, reason=validated.error)

    # Guard 1: scope.
    if not auth_service.has_scope(validated.scopes, REQUIRED_SCOPE):
      return error_response_from_code("INSUFFICIENT_SCOPE", log, details={"required_scope": REQUIRED_SCOPE, "granted_scopes": validated.scopes})

    user_id = validated.user_id
    key_company_id = validated.company_id
    # Guard 3: a test key reads its own bound company, labelled (there is no write to simulate).
    key_mode = validated.mode
  else:
    # requireAuth's session step, shared with with_route_context (user, transaction context, and the AAL2 check
    # once auth ports it).
    user = await authenticate_session_user(session, route_user)
    if user is None:
      return unauthorized_response()
    user_id = user.id

  # The key's bound company, else the active company. A user (or a companyless key) without one fails closed.
  company_id = key_company_id if key_company_id is not None else await companies_service.get_active_company_id(session, user_id)
  if not company_id:
    return error_response_from_code("FORBIDDEN", log)

  # Guard 2: membership re-check, API-key path only. The key's company is a snapshot from when it was minted; an
  # archived company is a deactivated tenant and stops feeding automation platforms.
  if key_company_id is not None:
    try:
      async with session.begin_nested():
        membership = (
          await session.execute(
            text(
              "SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id "  # noqa: ISC002
              "WHERE cm.user_id = :user_id AND cm.company_id = :company_id AND c.archived_at IS NULL"
            ),
            {"user_id": user_id, "company_id": company_id},
          )
        ).first()
    except Exception as e:
      log.error("failed to resolve company membership", error=repr(e))  # noqa: TRY400 (create_logger, not logging)
      return error_response_from_code("INTERNAL_ERROR", log, details={"reason": _reason(e)})
    if membership is None:
      # 404 rather than 403, as v1 and MCP: do not confirm the company exists to a caller no longer allowed to see it.
      return error_response_from_code("NOT_FOUND", log, details={"companyId": str(company_id)})

  try:
    query = validate_query(request.query_params, EventsQuerySchema, log=log, operation="events.list")
  except ValidationFailed as failed:
    return failed.response

  sql = "SELECT sequence, event_type, entity_id, data, created_at FROM event_log WHERE company_id = :company_id"
  params: dict[str, Any] = {"company_id": company_id, "limit": query.limit}
  if query.after is not None:
    sql += " AND sequence > :after"
    params["after"] = query.after
  statement = text(sql + (" AND event_type IN :types" if query.types else "") + " ORDER BY sequence ASC LIMIT :limit").columns(data=JSONB)
  if query.types:
    statement = statement.bindparams(bindparam("types", expanding=True))
    params["types"] = list(query.types)

  try:
    async with session.begin_nested():
      rows = (await session.execute(statement, params)).all()
  except Exception as e:
    log.error("event_log query failed", error=repr(e))  # noqa: TRY400 (create_logger, not logging)
    return error_response_from_code("INTERNAL_ERROR", log, details={"reason": _reason(e)})

  events = [
    {
      "sequence": row.sequence,
      "event_type": row.event_type,
      "entity_id": str(row.entity_id) if row.entity_id is not None else None,
      "data": minimise_event_data(row.data),
      "created_at": postgres_json_timestamptz(row.created_at),
    }
    for row in rows
  ]

  response = JSONResponse(
    {
      "data": events,
      "cursor": events[-1]["sequence"] if events else (query.after if query.after is not None else 0),
      "has_more": len(events) == query.limit,
    }
  )
  if key_mode == "test":
    response.headers[MODE_HEADER] = "test"
  return response
