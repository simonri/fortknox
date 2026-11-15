"""Public v1 API services. Stubs for the parts other modules need before public_api is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def with_api_v1(operation: str) -> Any:
  """src/lib/api/v1/with-api-v1.ts withApiV1: the v1 door around a handler (API-key auth, the registered scope, MFA
  and rate limits, the v1 envelopes); the handler receives the v1 context (session, user_id, request_id,
  allowed_company_ids). Mounts e.g. api.teams.portfolio.handle_portfolio_overview as GET /api/v1/portfolio/overview."""
  raise PortStub("src/lib/api/v1/with-api-v1.ts:withApiV1")


def v1_validation_error(ctx: Any, error: Any) -> Any:
  """src/lib/api/v1/errors.ts v1ValidationError: the 400 VALIDATION_ERROR envelope of a Zod error (or an
  `{issues: [{path, message}]}` object), each issue as {field, message} under error.details.issues."""
  raise PortStub("src/lib/api/v1/errors.ts:v1ValidationError")


def ok(data: Any, *, request_id: str) -> Any:
  """src/lib/api/v1/response.ts ok: the 200 `{data, meta: {request_id, api_version}}` envelope."""
  raise PortStub("src/lib/api/v1/response.ts:ok")
