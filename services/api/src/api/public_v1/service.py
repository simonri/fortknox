"""Public v1 API services. Stubs for the parts other modules need before public_api (wave 6) ports src/lib/api/v1
(PLAN 4.10)."""

from collections.abc import Awaitable, Callable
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

  async def check_company_access(self, company_id: UUID) -> Response | None:
    """The wrapper's company gate for a company the route resolved itself: membership, the key's company allowlist,
    and the write refusals for a viewer role or read-only key access. None when allowed, else the refusal (404 for a
    company the caller may not see)."""
    ...


type V1Handler = Callable[..., Awaitable[Response]]


async def run_v1(request: Request, operation: str, handler: V1Handler, **params: Any) -> Response:
  """Run `handler(ctx, **params)` behind withApiV1 for `operation`: API-key auth, the registered scope, idempotency,
  rate limit, test-key handling and the v1 error envelope. Stub (PLAN 4.10), needed by events.api.01 (POST
  /api/v1/webhook-deliveries/{id}/retry)."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:withApiV1")


async def v1_error_response(err: Any, log: Logger, *, request_id: str, details: Any = None, status: int | None = None) -> Response:
  """The v1 error envelope for a thrown value. Stub (PLAN 4.10), needed by events.api.01."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ErrorResponse")


async def v1_error_response_from_code(code: str, log: Logger, *, request_id: str, details: Any = None, status: int | None = None) -> Response:
  """The v1 error envelope for a known code. Stub (PLAN 4.10), needed by events.api.01."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ErrorResponseFromCode")


def ok(data: Any, *, request_id: str) -> Response:
  """The v1 success envelope `{ data, meta: { request_id, api_version } }` with status 200. Stub (PLAN 4.10), needed by
  events.api.01."""
  raise PortStub("src/lib/api/v1/response.ts:ok")


def generate_open_api_spec(base_url: str) -> dict[str, Any]:
  """The v1 OpenAPI document from the endpoint registry. Stub (PLAN 4.10), needed by events.api.01 (the webhook event
  catalogue test pins the create endpoint's event_type enum to it)."""
  raise PortStub("src/lib/api/v1/registry.ts:generateOpenApiSpec")


def webhooks_md() -> str:
  """The webhooks docs page as Markdown. Stub (PLAN 4.10), needed by events.api.01 (the catalogue test pins its
  "Event types" section)."""
  raise PortStub("src/lib/docs/content/webhooks.ts:WEBHOOKS_MD")


def with_api_v1(operation: str) -> Any:
  """src/lib/api/v1/with-api-v1.ts withApiV1: the v1 door around a handler (API-key auth, the registered scope, MFA
  and rate limits, the v1 envelopes); the handler receives the v1 context (session, user_id, request_id,
  allowed_company_ids). Mounts e.g. api.teams.portfolio.handle_portfolio_overview as GET /api/v1/portfolio/overview."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:withApiV1")


def v1_validation_error(ctx: Any, error: Any) -> Any:
  """src/lib/api/v1/errors.ts v1ValidationError: the 400 VALIDATION_ERROR envelope of a Zod error (or an
  `{issues: [{path, message}]}` object), each issue as {field, message} under error.details.issues."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ValidationError")


def encode_default_cursor(row: dict[str, Any] | None) -> str | None:
  """src/lib/api/v1/pagination.ts encodeDefaultCursor: the (created_at, id) boundary row as an opaque base64url-JSON
  cursor `{ts, id}`, None for no row. Stub (PLAN 4.10), needed by documents.api.02 (the archive and inbox lists)."""
  raise PortStub("src/lib/api/v1/pagination.ts:encodeDefaultCursor")


def decode_default_cursor(cursor: str | None) -> dict[str, str] | None:
  """src/lib/api/v1/pagination.ts decodeDefaultCursor: `{ts, id}` of a cursor from encodeDefaultCursor, None when it
  is missing or malformed (ts not an ISO timestamp, id not a UUID): the caller starts over. Stub (PLAN 4.10), needed
  by documents.api.02."""
  raise PortStub("src/lib/api/v1/pagination.ts:decodeDefaultCursor")
