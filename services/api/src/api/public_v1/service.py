"""Public v1 API services. Stubs for the parts other modules need before public_api (wave 6) ports src/lib/api/v1
(PLAN 4.10)."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.common.logger import Logger
from api.common.port_stub import PortStub

# src/lib/api/v1/version.ts:API_V1_VERSION (stub: value copied verbatim; public_api owns it). Pinned by
# tests/parity/events/test_parity_events.py against the recorded TS value.
API_V1_VERSION = "2026-05-12"


class V1RouteContext(Protocol):
  """The slice of withApiV1's route context a v1 handler uses (src/lib/api/v1/with-api-v1.ts)."""

  request_id: str
  log: Logger
  session: AsyncSession
  scopes: list[str]
  user_id: UUID
  api_key_id: UUID | None
  idempotency_key: str | None
  """The request's Idempotency-Key header, for a handler that claims the key itself (`handlerIdempotency`)."""

  async def check_company_access(self, company_id: UUID, *, not_found_details: dict[str, Any] | None = None) -> Response | None:
    """The wrapper's company gate for a company the route resolved itself: membership, the key's company allowlist,
    and the write refusals for a viewer role or read-only key access. None when allowed, else the refusal (404 for a
    company the caller may not see, carrying `not_found_details`, so it reads like the route's own 404)."""
    ...


type V1Handler = Callable[..., Awaitable[Response]]


class IdempotencyClaim(Protocol):
  """src/lib/api/idempotency.ts IdempotencyClaim: a held Idempotency-Key, settled once the handler answered."""

  async def complete(self, status: str, body: dict[str, Any]) -> None:
    """Store the answer, replayed to a repeat with the same key."""
    ...

  async def release(self) -> None:
    """Give the key up without an answer: a repeat is judged again."""
    ...


@dataclass(frozen=True, slots=True)
class IdempotencyClaimed:
  claim: IdempotencyClaim


@dataclass(frozen=True, slots=True)
class IdempotencyAnswered:
  """A replay of the first answer, or the 409 for a key in progress or reused with another request."""

  response: Response


async def claim_v1_idempotency_key(
  session: AsyncSession,
  *,
  user_id: UUID,
  company_id: UUID,
  scope: str,
  key: str,
  request_hash: str,
  request_id: str,
  log: Logger,
) -> IdempotencyClaimed | IdempotencyAnswered:
  """src/lib/api/v1/with-api-v1.ts claimV1IdempotencyKey: claim the key for a handler that claims it itself. Stub
  (PLAN 4.10), needed by events.delta.01 (the delivery retry)."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:claimV1IdempotencyKey")


def v1_request_hash(request: Request, body: Any, dry_run: bool) -> str:
  """src/lib/api/v1/with-api-v1.ts v1RequestHash: the idempotency hash of method, path, body and dry-run. Stub
  (PLAN 4.10), needed by events.delta.01."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:v1RequestHash")


async def run_v1(request: Request, operation: str, handler: V1Handler, /, *, handler_idempotency: bool = False, **params: Any) -> Response:
  """Run `handler(ctx, **params)` behind withApiV1 for `operation`: API-key auth, the registered scope, idempotency,
  rate limit, test-key handling and the v1 error envelope. `handler_idempotency` is withApiV1's
  `{ handlerIdempotency: true }` option: the handler replays the Idempotency-Key itself (claim_v1_idempotency_key),
  because the wrapper's cache is keyed by the URL's :companyId and the route has none; withApiV1 records it in the
  handler contract that the v1 write-idempotency contract test reads. Stub (PLAN 4.10), needed by events.api.01 (POST
  /api/v1/webhook-deliveries/{id}/retry, which passes handler_idempotency=True)."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:withApiV1")


async def v1_error_response(err: Any, log: Logger, *, request_id: str, details: Any = None, status: int | None = None) -> Response:
  """The v1 error envelope for a thrown value. Stub (PLAN 4.10), needed by events.api.01."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ErrorResponse")


async def v1_error_response_from_code(
  code: str,
  log: Logger,
  *,
  request_id: str,
  details: Any = None,
  status: int | None = None,
  message_sv: str | None = None,
  message_en: str | None = None,
  remediation: Any = None,
) -> Response:
  """The v1 error envelope for a known code. `message_sv` and `message_en` are the thrower's own sentences and `remediation` replaces the
  registry's next step (recovery_hint). Stub (PLAN 4.10), needed by events.api.01."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ErrorResponseFromCode")


def ok(data: Any, *, request_id: str, status: int = 200, warnings: list[dict[str, str]] | None = None) -> Response:
  """The v1 success envelope `{ data, meta: { request_id, api_version, warnings? } }`; `created` is this with status 201.
  Stub (PLAN 4.10), needed by events.api.01."""
  raise PortStub("src/lib/api/v1/response.ts:ok")


def dry_run_preview(preview: Any, *, request_id: str, log: Logger, preview_token: str | None = None) -> Response:
  """src/lib/api/v1/dry-run.ts dryRunPreview: the preview in the v1 envelope, `data: {dry_run: true, preview, preview_token?}`. Stub (PLAN
  4.10), needed by agent.api.07."""
  raise PortStub("src/lib/api/v1/dry-run.ts:dryRunPreview")


def register_endpoint(definition: Mapping[str, Any]) -> None:
  """src/lib/api/v1/registry.ts registerEndpoint: publish an endpoint in the OpenAPI document. `definition` is the TS's EndpointDefinition
  in snake_case, its schemas pydantic models. Stub (PLAN 4.10), needed by agent.api.11 (api.operations.v1)."""
  raise PortStub("src/lib/api/v1/registry.ts:registerEndpoint")


def data_envelope(schema: Any) -> Any:
  """src/lib/api/v1/registry.ts dataEnvelope: the success response's schema, `{data: schema, meta}`. Stub (PLAN 4.10), needed by
  agent.api.11 (api.operations.v1)."""
  raise PortStub("src/lib/api/v1/registry.ts:dataEnvelope")


def add_handles(data: Any, *, resource: str, id_field: str = "id", at: str | None = None) -> Any:
  """src/lib/api/v1/handles.ts addHandles: `data` with the typed `handle` (pop_...) stamped on its resource objects, per the declaration
  `{type: resource, idField, at}`. Stub (PLAN 4.10), needed by agent.api.11 (the staged write's 202, STAGED_PENDING_OPERATION_HANDLES)."""
  raise PortStub("src/lib/api/v1/handles.ts:addHandles")


async def get_operation(session: AsyncSession, operation_id: UUID, company_id: UUID) -> dict[str, Any] | None:
  """src/lib/api/v1/operations.ts getOperation: the company's row in `operations` with its columns (timestamps as PostgREST
  prints them), or None. Stub (PLAN 4.10), needed by agent.api.02 (GET /api/v1/operations/{id})."""
  raise PortStub("src/lib/api/v1/operations.ts:getOperation")


async def fail_abandoned_operation(session: AsyncSession, row: dict[str, Any], log: Logger) -> dict[str, Any]:
  """src/lib/api/v1/operations.ts failAbandonedOperation: the row, written `failed` with OPERATION_ABANDONED first when it has
  been `running` for more than 900 s. Stub (PLAN 4.10), needed by agent.api.02 (GET /api/v1/operations/{id})."""
  raise PortStub("src/lib/api/v1/operations.ts:failAbandonedOperation")


def generate_open_api_spec(base_url: str) -> dict[str, Any]:
  """The v1 OpenAPI document from the endpoint registry. Stub (PLAN 4.10), needed by events.api.01 (the webhook event
  catalogue test pins the create endpoint's event_type enum to it)."""
  raise PortStub("src/lib/api/v1/registry.ts:generateOpenApiSpec")


def webhooks_md() -> str:
  """The webhooks docs page as Markdown. Stub (PLAN 4.10), needed by events.api.01 (the catalogue test pins its
  "Event types" section)."""
  raise PortStub("src/lib/docs/content/webhooks.ts:WEBHOOKS_MD")


def with_api_v1(
  operation: str,
  handler: V1Handler,
  *,
  require_scope: str | None = None,
  door_operation: Any = None,
  require_idempotency_key: bool = False,
  read_only: bool = False,
) -> V1Handler:
  """src/lib/api/v1/with-api-v1.ts withApiV1: the v1 door around a handler (API-key auth, the registered scope, MFA
  and rate limits, the v1 envelopes); the handler receives the v1 context (session, user_id, request_id,
  allowed_company_ids). Mounts e.g. api.teams.portfolio.handle_portfolio_overview as GET /api/v1/portfolio/overview.
  An operation's handler (api.operations.v1, whose V1OperationContext it reads) is called as `handler(request, ctx, params)`;
  `door_operation` is the operation behind the door, for the member permission check."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:withApiV1")


def v1_validation_error(ctx: Any, error: Any) -> Any:
  """src/lib/api/v1/errors.ts v1ValidationError: the 400 VALIDATION_ERROR envelope of a Zod error (or an
  `{issues: [{path, message}]}` object), each issue as {field, message} under error.details.issues."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ValidationError")


def decode_default_cursor(cursor: str | None) -> dict[str, str] | None:
  """src/lib/api/v1/pagination.ts decodeDefaultCursor: the `{ts, id}` keyset position of a base64url-JSON cursor, or
  None when it is missing or malformed (`ts` an ISO 8601 timestamp, `id` a UUID). Stub (PLAN 4.10), needed by
  bookkeeping.api.09 (listAuditLogPage)."""
  raise PortStub("src/lib/api/v1/pagination.ts:decodeDefaultCursor")


def encode_default_cursor(row: dict[str, Any] | None) -> str | None:
  """src/lib/api/v1/pagination.ts encodeDefaultCursor: the opaque cursor of a (created_at, id) boundary row, None for
  no row. Stub (PLAN 4.10), needed by bookkeeping.api.09 (listAuditLogPage)."""
  raise PortStub("src/lib/api/v1/pagination.ts:encodeDefaultCursor")


async def check_period_lock(session: AsyncSession, company_id: UUID | str, date: str) -> dict[str, Any]:
  """src/lib/api/v1/check-period-lock.ts checkPeriodLock: the period-lock verdict for a date, `{locked, reason?,
  fiscal_period_id?}` (reason company_lock_date_covers / period_is_closed / period_locked_at_set, lookup_failed when the
  verdict could not be read, or no_fiscal_period when unlocked for want of a covering period: the engine's ensure-period
  helper creates one). A check before the write, for a structured answer; the DB triggers stay authoritative. Ported ahead
  with its TS body by banking.delta.17, whose categorize service asks it on every booking (stubs/banking.csv);
  public_api.api.11 closes the file."""
  from api.bookkeeping.period_status import resolve_period_lock_for_date

  verdict = await resolve_period_lock_for_date(session, company_id, date)
  status = verdict.status
  if status.lookup_failed:
    return {"locked": True, "reason": "lookup_failed"}
  period = {"fiscal_period_id": status.period_id} if status.period_id else {}
  if verdict.layer == "company_lock_date":
    return {"locked": True, "reason": "company_lock_date_covers", **period}
  if status.status == "closed":
    return {"locked": True, "reason": "period_is_closed", **period}
  if status.status == "locked":
    return {"locked": True, "reason": "period_locked_at_set", **period}
  if not status.period_id:
    return {"locked": False, "reason": "no_fiscal_period"}
  return {"locked": False, **period}


def next_cursor_from_page(rows: list[dict[str, Any]], limit: int) -> str | None:
  """src/lib/api/v1/pagination.ts nextCursorFromPage: the cursor of the page's last row when the query fetched one
  row past `limit` (there is a next page), else None. Stub (PLAN 4.10), needed by banking.api.06
  (lib/payments/batch-operations.ts listPaymentBatches)."""
  raise PortStub("src/lib/api/v1/pagination.ts:nextCursorFromPage")
