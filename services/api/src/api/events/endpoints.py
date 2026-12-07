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

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Row, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.api_keys import service as api_keys_service
from api.auth.invoicer_role import role_allows_scope
from api.auth.require_auth import OptionalUserInfo, require_auth
from api.common.api_schemas.periods import EventsQuerySchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import unauthorized_response
from api.common.validate import ValidationFailed, validate_query
from api.companies import entitlements
from api.companies import service as companies_service
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.logging import Logger
from api.postgres import DBSession
from api.webhooks.handler import minimise_payload
from api.webhooks.public_events import closed_event_families, refused_event_family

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


def _reason(error: Exception) -> Any:
  message = get_error_message(error)
  return None if message is UNDEFINED else message


def _session_holds_every_scope(_scope: str) -> bool:
  return True


MAX_TYPE_READS = 100
"""More distinct types than this, more than there are event types, are read in one query with IN rather than as that
many reads."""

_EVENT_COLUMNS = "sequence, event_type, entity_id, data, created_at"


async def read_event_page(
  session: AsyncSession,
  *,
  company_id: UUID,
  after: int | None,
  limit: int,
  event_types: Sequence[str],
  closed_prefixes: Sequence[str],
) -> list[Row[Any]]:
  """One page of a company's events after the cursor, in sequence order. `event_types` are distinct (none reads every
  type); `closed_prefixes` are the event families the caller may not read.

  Named types are read one type at a time, each with an equality on event_type: with
  idx_event_log_company_type_sequence that is one range in sequence order, and the read stops after the page. An IN
  filter cannot be served in that order, and the planner walked every event of the company instead (crm#2142).

  1. With several types, first the company's newest sequence: the horizon. Bounded by it every later read sees the
     events committed before it was read, so an event written after it waits for the next page instead of being passed
     by the cursor.
  2. Per type, the sequences only, at most `limit`: an index-only read. Each type's first `limit` events after the
     cursor hold every event of the merged page.
  3. The page's rows, by sequence.

  The reads run one after another on the request's session (Accounted ran four at a time); after a failed read the
  rest are not started. Raises on a failed read."""
  base = "FROM event_log WHERE company_id = :company_id" + "".join(f" AND event_type NOT LIKE :closed_{i}" for i in range(len(closed_prefixes)))
  params: dict[str, Any] = {"company_id": company_id, **{f"closed_{i}": f"{prefix}%" for i, prefix in enumerate(closed_prefixes)}}

  async def fetch(sql: str, extra: dict[str, Any], *, expanding: str | None = None) -> list[Row[Any]]:
    statement = text(sql).columns(data=JSONB) if sql.startswith(f"SELECT {_EVENT_COLUMNS}") else text(sql)
    if expanding is not None:
      statement = statement.bindparams(bindparam(expanding, expanding=True))
    async with session.begin_nested():
      return list((await session.execute(statement, {**params, **extra})).all())

  cursor = " AND sequence > :after" if after is not None else ""
  if not event_types or len(event_types) > MAX_TYPE_READS:
    in_types = " AND event_type IN :types" if event_types else ""
    return await fetch(
      f"SELECT {_EVENT_COLUMNS} {base}{cursor}{in_types} ORDER BY sequence ASC LIMIT :limit",
      {"after": after, "limit": limit, "types": list(event_types)},
      expanding="types" if event_types else None,
    )

  horizon: int | None = None
  if len(event_types) > 1:
    newest = await fetch("SELECT sequence FROM event_log WHERE company_id = :company_id ORDER BY sequence DESC LIMIT 1", {})
    horizon = newest[0].sequence if newest else None
    # Nothing new since the cursor: no type has an event to read.
    if horizon is None or (after is not None and horizon <= after):
      return []

  bound = " AND sequence <= :horizon" if horizon is not None else ""
  sequences: list[int] = []
  for event_type in event_types:
    rows = await fetch(
      f"SELECT sequence {base} AND event_type = :event_type{cursor}{bound} ORDER BY sequence ASC LIMIT :limit",
      {"event_type": event_type, "after": after, "horizon": horizon, "limit": limit},
    )
    sequences.extend(row.sequence for row in rows)

  page = sorted(sequences)[:limit]
  if not page:
    return []
  return await fetch(f"SELECT {_EVENT_COLUMNS} {base} AND sequence IN :page ORDER BY sequence ASC", {"page": page}, expanding="page")


@router.get("/events", summary="Poll the event log", response_model=None)
async def list_events(request: Request, session: DBSession, route_user: OptionalUserInfo) -> Response:
  key_company_id = None
  key_mode = "live"
  # The scoped event families (payroll:read for salary_run.* and agi.*, agent:read for company_question.*) need their
  # scope on an API key, the same gate webhook registration applies: the pull feed never hands out what the push
  # surface withholds. A session user reads them as in the app.
  holds_family_scope: Callable[[str], bool] = _session_holds_every_scope

  token = api_keys_service.extract_bearer_token(request.headers.get("authorization"))
  if token is not None and token.startswith("gnubok_sk_"):
    validated = await api_keys_service.validate_api_key(session, token)
    if isinstance(validated, api_keys_service.ApiKeyError):
      # 401 (bad, unknown or refresh token), 429 (rate limit) or a coded refusal (a paused agent, a suspended service
      # account), on the canonical envelope as v1 does.
      code = getattr(validated, "code", None) or ("RATE_LIMITED" if validated.status == 429 else "UNAUTHORIZED")
      return error_response_from_code(code, log, reason=validated.error)

    # Guard 1: scope.
    if not api_keys_service.has_scope(validated.scopes, REQUIRED_SCOPE):
      return error_response_from_code("INSUFFICIENT_SCOPE", log, details={"required_scope": REQUIRED_SCOPE, "granted_scopes": validated.scopes})

    key_scopes = validated.scopes
    holds_family_scope = lambda scope: api_keys_service.has_scope(key_scopes, scope)  # noqa: E731
    user_id = UUID(validated.user_id)
    key_company_id = UUID(validated.company_id) if validated.company_id is not None else None
    # Guard 3: a test key reads its own bound company, labelled (there is no write to simulate).
    key_mode = validated.mode
  else:
    # requireAuth, as with_route_context runs it: the user (an erased account's token is dead), the MFA step-up on
    # hosted, and the user as the transaction context.
    auth = await require_auth(session, route_user)
    if auth.error is not None or auth.user is None:
      return auth.error or unauthorized_response()
    user_id = auth.user.id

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
              "SELECT cm.company_id, cm.role FROM company_members cm JOIN companies c ON c.id = cm.company_id "  # noqa: ISC002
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

    role = str(membership.role)
    # The invoicing-only role reaches customers, invoices and articles; the event log spans the whole company.
    if not role_allows_scope(role, REQUIRED_SCOPE):
      log.warning("invoicer membership refused the event log", companyId=str(company_id))
      return error_response_from_code(
        "FORBIDDEN",
        log,
        reason="role_scope_limited",
        details={"code": "ROLE_SCOPE_LIMITED", "companyId": str(company_id), "required_scope": REQUIRED_SCOPE},
      )
    # Multi-user seat gate, as the v1 wrapper and MCP apply it: a non-owner membership in a frozen company gets no
    # events either. Owners pass without a read.
    if not await entitlements.is_membership_active(session, company_id, role):
      log.warning("multi-user seat gate refused frozen membership", companyId=str(company_id))
      return error_response_from_code(
        "FORBIDDEN",
        log,
        reason="multi_user_frozen",
        details={
          "companyId": str(company_id),
          "capability": "multi_user",
          "message": "Company is paused for this account: multiple users require a paid plan. Ask the company owner to upgrade.",
        },
      )

  try:
    query = validate_query(request.query_params, EventsQuerySchema, log=log, operation="events.list")
  except ValidationFailed as failed:
    return failed.response

  # Asking for a type of a scoped family by name without its scope is refused rather than answered with an empty page
  # the caller would poll forever.
  refused = refused_event_family(query.types or [], holds_family_scope)
  if refused is not None:
    return error_response_from_code(
      "INSUFFICIENT_SCOPE",
      log,
      details={
        "required_scope": refused.scope,
        "reason": f"Reading {', '.join(refused.event_types)} requires {refused.scope} in addition to {REQUIRED_SCOPE}.",
      },
    )

  try:
    rows = await read_event_page(
      session,
      company_id=company_id,
      after=query.after,
      limit=query.limit,
      event_types=list(dict.fromkeys(query.types or [])),
      closed_prefixes=[prefix for family in closed_event_families(holds_family_scope) for prefix in family.prefixes],
    )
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
