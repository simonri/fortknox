"""Integration routes: per-company key/value data and settings, and the dispatcher for integration-declared API routes.

Ports of src/app/api/extensions/[sector]/[slug]/data/route.ts (GET/POST/DELETE /extensions/{sector}/{slug}/data)
and src/app/api/extensions/ext/[...path]/route.ts (/extensions/ext/{extension_id}/{route path}, every method). Plus
GET /extensions/catalog, the registry the three /extensions pages read at render (integrations_core.web.01).

The data route keys its rows by `<sector>/<slug>`, unlike the context factory, which keys them by the bare extension
id.

Importing this module loads the configured integrations into the registry, as the dispatcher's route.ts called
ensureInitialized() at module load (Accounted's registry now loads lazily on get; that is the registry's delta).
"""

import time
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.auth import service as auth_service
from api.auth.require_auth import require_auth
from api.auth.schemas import UserInfo
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db import DBContext, set_session_context
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.http import private_no_store
from api.common.js_error import UNDEFINED, truthy
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.logger import create_logger
from api.common.observability.trace_context import run_request_in_trace, trace_id_from_request
from api.common.route_context import RouteContext, bearer_request_user, with_route_context
from api.companies.active_company import ActiveCompanyFacts, CompanyContextError, get_active_company_id
from api.companies.branding import get_request_app_name
from api.companies.capabilities import require_capability
from api.companies.http import RouteUser
from api.companies.http import require_auth as require_route_user
from api.companies.member_permissions.shadow import TodayOutcome, session_shadow
from api.companies.modules.package_doors import start_package_for_key
from api.companies.modules.package_gate import package_start_refusal
from api.companies.scoping import clear_scope, scope_session
from api.companies.tab_guard import (
  ACTIVE_COMPANY_CHANGED_MESSAGE_EN,
  ACTIVE_COMPANY_CHANGED_MESSAGE_SV,
  ACTIVE_COMPANY_CHANGED_STATUS,
  ACTIVE_COMPANY_HEADER,
  TAB_COMPANY_HEADER,
  should_refuse_for_tab_company,
)
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.integrations import sectors
from api.integrations.catalog import workspace_keys
from api.integrations.completion_log import read_completion_log, should_write_completion_log
from api.integrations.context_factory import create_extension_context
from api.integrations.loader import load_extensions
from api.integrations.registry import extension_registry
from api.integrations.types import ApiRouteDefinition
from api.postgres import DBSession
from api.settings import settings

router = APIRouter(tags=["integrations"])

dispatcher_log = create_logger("extension-dispatcher")

load_extensions()


# ── Shared helpers ────────────────────────────────────────────────────────────────────────────────────────────────


def _error_body(error: Any) -> dict[str, Any]:
  """`{ error: getUserErrorMessage(error) }`: an undefined message drops the key, as JSON.stringify did."""
  message = get_error_message(error)
  return {} if message is UNDEFINED else {"error": message}


def _search_param(request: Request, name: str) -> str | None:
  """URLSearchParams.get: the first value of a repeated key (Starlette's QueryParams.get returns the last)."""
  values = request.query_params.getlist(name)
  return values[0] if values else None


def _row(mapping: Any) -> dict[str, Any]:
  """An extension_data row as PostgREST's JSON carried it."""
  out: dict[str, Any] = {}
  for key, value in dict(mapping).items():
    if isinstance(value, UUID):
      out[key] = str(value)
    elif hasattr(value, "tzinfo") and hasattr(value, "isoformat"):
      out[key] = postgres_json_timestamptz(value)
    else:
      out[key] = value
  return out


def _text_column(value: Any) -> str:
  """A JSON body value bound to a text column the way PostgREST coerced it: a string as is, anything else as JSON."""
  return value if isinstance(value, str) else js_stringify(value)


_COLUMNS = "id, user_id, extension_id, key, value, created_at, updated_at, company_id"

# The PostgREST upsert of the TS: conflict target (company_id, extension_id, key), every sent column updated.
_UPSERT = f"""
  INSERT INTO extension_data (user_id, company_id, extension_id, key{{value_column}})
  VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :e, :k{{value_bind}})
  ON CONFLICT (company_id, extension_id, key)
  DO UPDATE SET user_id = EXCLUDED.user_id, company_id = EXCLUDED.company_id, extension_id = EXCLUDED.extension_id,
    key = EXCLUDED.key{{value_update}}
  RETURNING {_COLUMNS}
"""


async def _upsert(ctx: RouteContext, extension_id: str, key: Any, value: Any) -> dict[str, Any]:
  """Upsert one row and return it (`.upsert(...).select().single()`). `value` UNDEFINED leaves the column out, as
  JSON.stringify left out an undefined property; None binds SQL NULL."""
  if value is UNDEFINED:
    statement = _UPSERT.format(value_column="", value_bind="", value_update="")
    params: dict[str, Any] = {}
  else:
    statement = _UPSERT.format(value_column=", value", value_bind=", CAST(:v AS jsonb)", value_update=", value = EXCLUDED.value")
    params = {"v": None if value is None else js_stringify(to_js_value(value))}
  params.update({"u": str(ctx.user.id), "c": str(ctx.company_id), "e": extension_id, "k": _text_column(key)})
  async with ctx.session.begin_nested():
    row = (await ctx.session.execute(text(statement), params)).mappings().one()
  return _row(row)


# ── /extensions/ext/{extension_id}/{route path} ──────────────────────────────────────────────────────────────────

# Registered before the data and settings routes: /extensions/ext/<id>/data would otherwise match
# /extensions/{sector}/{slug}/data, where Next.js let the static `ext` segment win over [sector].


class _FeatureFlag:
  def __init__(self, setting: str, disabled_message: str) -> None:
    self.setting = setting
    self.disabled_message = disabled_message


# Per-integration runtime feature flags: ops can switch an integration off without a redeploy or a config change
# (phased rollouts). Checked on every request: unless the setting is exactly "true" the dispatcher answers 503 with
# code EXTENSION_DISABLED, which the panels detect by status and code.
EXTENSION_FEATURE_FLAGS: dict[str, _FeatureFlag] = {
  "skatteverket": _FeatureFlag("SKATTEVERKET_ENABLED", "Skatteverket-integrationen är inte aktiverad i denna miljö."),
}


def generate_request_id() -> str:
  return f"req_{uuid4()}"


def _json_bytes(body: Any) -> bytes:
  return js_stringify(body).encode()


def decorate_response(response: Response, request_id: str, *, declare_charset: bool = True) -> Response:
  """Make the inbound request findable in the logs by id:

  1. set the `X-Request-Id` header if missing
  2. for a JSON error envelope (`{"error": {"code", ...}}`) that came back without a requestId, inject one into the
     body so the toast can show `Felreferens: req_...`

  JSON responses also get `charset=utf-8` declared on their content-type, unless the caller passes
  `declare_charset=False`.

  Non-JSON responses (HTML for OAuth callbacks, file downloads) only get the header: body rewriting is reserved for
  the canonical envelope shape."""
  if "x-request-id" not in response.headers:
    response.headers["X-Request-Id"] = request_id

  # Declare the encoding on JSON. The bytes are already UTF-8 (JSON is UTF-8 by definition, RFC 8259), but a client
  # that falls back to Latin-1 when no charset is declared renders "är" as "Ã¤r". JSON only: other content types
  # (event streams, PDFs, payment files, exports) go out as the handler set them.
  declared_type = response.headers.get("content-type")
  if declare_charset and declared_type and declared_type.lower().startswith("application/json") and "charset=" not in declared_type.lower():
    response.headers["content-type"] = f"{declared_type}; charset=utf-8"

  if not 200 <= response.status_code <= 299:
    content_type = response.headers.get("content-type") or ""
    if "application/json" in content_type:
      try:
        body = json_parse(response.body)
      except (AttributeError, ValueError, TypeError):
        # A streamed body, or one that isn't valid JSON: leave it alone.
        return response
      error = body.get("error") if isinstance(body, dict) else None
      if isinstance(error, dict) and isinstance(error.get("code"), str) and not truthy(error.get("requestId", UNDEFINED)):
        content = _json_bytes({**body, "error": {**error, "requestId": request_id}})
        augmented = Response(content=content, status_code=response.status_code)
        augmented.raw_headers = [(k, v) for k, v in response.raw_headers if k.lower() != b"content-length"] + [(b"content-length", str(len(content)).encode())]
        return augmented

  return response


def with_active_company_header(response: Response, company_id: UUID) -> Response:
  """withActiveCompanyHeader (lib/api/with-route-context.ts): name the company the server acted on."""
  response.headers[ACTIVE_COMPANY_HEADER] = str(company_id)
  return response


def match_path(pattern: str, request_path: str) -> dict[str, str] | None:
  """Match a request path against a route pattern with `:param` wildcards (e.g. /:id/confirm): the extracted params,
  or None on a mismatch."""
  pattern_parts = [p for p in pattern.split("/") if p]
  request_parts = [p for p in request_path.split("/") if p]
  if len(pattern_parts) != len(request_parts):
    return None

  params: dict[str, str] = {}
  for pattern_part, request_part in zip(pattern_parts, request_parts, strict=True):
    if pattern_part.startswith(":"):
      params[pattern_part[1:]] = request_part
    elif pattern_part != request_part:
      return None
  return params


def _with_path_params(request: Request, params: dict[str, str]) -> Request:
  """The request with each path param set as the `_<name>` query param (URLSearchParams.set: the first occurrence
  replaced in place, later ones removed, appended when absent). The body stream is handed over unread."""
  if not params:
    return request
  pairs = parse_qsl(request.scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
  for name, value in params.items():
    key = f"_{name}"
    index = next((i for i, (k, _) in enumerate(pairs) if k == key), None)
    if index is None:
      pairs.append((key, value))
    else:
      pairs = [p for i, p in enumerate(pairs) if p[0] != key or i == index]
      pairs[index] = (key, value)
  scope = {**request.scope, "query_string": urlencode(pairs).encode("latin-1")}
  return Request(scope, receive=request.receive)


def _ms(start: float) -> int:
  return round((time.perf_counter() - start) * 1000)


_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH"]


# Out of the OpenAPI schema like the storage proxy: a catch-all whose shape is each integration's own.
@router.api_route("/extensions/ext/{path:path}", methods=_METHODS, include_in_schema=False)
async def dispatch_extension_route(
  request: Request,
  path: str,
  route_session: DBSession,
  route_user: Annotated[UserInfo | None, Depends(bearer_request_user)],
) -> Response:
  """Run the dispatch in the request's trace scope (api.common.observability.trace_context): the trace of a valid
  `traceparent` header, else a new one, named on the response in X-Trace-Id unless the handler named its own (the
  MCP dispatch reads a trace per JSON-RPC message)."""
  trace_id = trace_id_from_request(request)
  return await run_request_in_trace(trace_id, lambda: _dispatch_request(request, path, route_session, route_user, trace_id))


async def _dispatch_request(request: Request, path: str, route_session: DBSession, route_user: UserInfo | None, trace_id: str) -> Response:
  """Catch-all for integration-declared API routes: /extensions/ext/{extension_id}/{...route path}, e.g.
  POST /extensions/ext/mcp-server/mcp -> the mcp-server integration's POST /mcp.

  Looks the integration up in the registry, applies its feature flag, matches method and path pattern (path params
  become `_<name>` query params), then authenticates (unless the route skips auth), resolves the company (unless it
  skips the company context), applies the declared role gates and the paywall, and calls the handler with an
  ExtensionContext as the signed-in user.

  Like Accounted's dispatcher it refuses a write from a tab that shows another company (ACTIVE_COMPANY_CHANGED),
  records the permission shadow beside the role gates and refuses a package start while the package is off (tenancy's
  tab-guard, permissions shadow and package doors, wired by the tenancy module gate). Accounted's dispatcher also runs
  the request in its trace scope (X-Trace-Id) and refuses the invoicing-only role; those are the owners' stubs
  (api.common.observability.trace_context, api.auth.invoicer_role) that they wire into both session doors
  (FOLLOWUPS)."""
  request_id = generate_request_id()
  start = time.perf_counter()
  segments = [s for s in path.split("/") if s]

  if not segments:
    return decorate_response(JSONResponse({"error": "Invalid extension route"}, status_code=400), request_id)

  extension_id, *rest = segments
  route_path = "/" + "/".join(rest)
  method = request.method

  log = dispatcher_log.child({"requestId": request_id, "traceId": trace_id, "extensionId": extension_id, "routePath": route_path, "method": method})

  extension = extension_registry.get(extension_id)
  if extension is None or not extension.api_routes:
    log.warn("extension not found")
    return decorate_response(JSONResponse({"error": "Extension not found"}, status_code=404), request_id)

  # Per-integration feature flag (the panels inspect the 503 + code to render an "integration disabled" state).
  flag = EXTENSION_FEATURE_FLAGS.get(extension_id)
  if flag is not None and getattr(settings, flag.setting, "") != "true":
    return decorate_response(
      JSONResponse({"error": flag.disabled_message, "code": "EXTENSION_DISABLED"}, status_code=503),
      request_id,
    )

  # Match the route BEFORE auth so skip_auth (e.g. OAuth callbacks) can be honoured.
  matched_route: ApiRouteDefinition | None = None
  extracted_params: dict[str, str] = {}
  for route in extension.api_routes:
    if route.method != method:
      continue
    route_params = match_path(route.path, route_path)
    if route_params is not None:
      matched_route = route
      extracted_params = route_params
      break

  if matched_route is None:
    return decorate_response(JSONResponse({"error": "Route not found"}, status_code=404), request_id)
  route = matched_route

  # skip_auth routes (OAuth callbacks, inbound webhooks): no user auth, no capability gate; dispatch immediately.
  if route.skip_auth:
    handler_request = _with_path_params(request, extracted_params)
    response = await route.handler(handler_request, None)
    # The handler may name the call (the MCP endpoint: method, tool, key) or mark it as protocol chatter that needs
    # no line (api.integrations.completion_log).
    note = read_completion_log(handler_request)
    if should_write_completion_log(note, response.status_code):
      log.info("extension call completed", {"durationMs": _ms(start), "status": response.status_code, **(note.fields if note else {})})
    # A skip_auth handler answers an outside caller (an OAuth provider, a webhook sender, an MCP client) that may
    # match on the content-type: it goes out exactly as the handler set it.
    return decorate_response(response, request_id, declare_charset=False)

  # requireAuth: the user, and on hosted the MFA (AAL2) step-up. This dispatcher is the single chokepoint for the
  # whole enabled-integration surface, so the step-up here covers all of it.
  auth = await require_auth(route_session, route_user)
  if auth.error is not None or auth.user is None:
    return decorate_response(auth.error or JSONResponse({"error": "Unauthorized"}, status_code=401), request_id)
  user = auth.user

  handler_request = _with_path_params(request, extracted_params)

  # Authenticated routes that run before a company exists (TIC /lookup during onboarding) dispatch without a context.
  if route.skip_company_context:
    response = await route.handler(handler_request, None)
    log.info("extension call completed", {"durationMs": _ms(start), "status": response.status_code, "userId": str(user.id)})
    return decorate_response(response, request_id)

  # The active company, answered as a core route answers it (resolveSessionCompany, as with_route_context resolves
  # it): no company to resolve is COMPANY_CONTEXT_MISSING (400); a resolution that failed is TRANSIENT_ERROR (503,
  # retryable), and no other company is tried in its place. Any other failure is not an answer about the company and
  # propagates.
  error_log = structlog.get_logger("extension-dispatcher").bind(requestId=request_id, extensionId=extension_id, userId=str(user.id))
  resolved = ActiveCompanyFacts()
  try:
    company_id = await get_active_company_id(route_session, user.id, resolved)
  except CompanyContextError as e:
    if e.code != "resolution_failed":
      raise
    log.child({"userId": str(user.id)}).error("failed to resolve active company", e)
    transient = error_response_from_code("TRANSIENT_ERROR", error_log, request_id=request_id, reason="active company resolution failed")
    return decorate_response(transient, request_id)
  if not company_id:
    return decorate_response(error_response_from_code("COMPANY_CONTEXT_MISSING", error_log, request_id=request_id), request_id)
  gate_log = error_log.bind(companyId=str(company_id))

  # Every answer from here on names the company the server acted on (ACTIVE_COMPANY_HEADER), the refusals of the
  # gates below included.
  def answer(response: Response) -> Response:
    return with_active_company_header(decorate_response(response, request_id), company_id)

  # A write from a tab that shows another company than the session has active now is refused before anything runs, as
  # with_route_context refuses it. The status and messages are the pin's registry entry, which error_registry.py gains
  # when platform regenerates it (FOLLOWUPS).
  if should_refuse_for_tab_company(
    method=method,
    pathname=request.url.path,
    tab_company_header=request.headers.get(TAB_COMPANY_HEADER),
    active_company_id=str(company_id),
  ):
    log.warn("extension call refused: the tab shows another company than the active one", {"userId": str(user.id)})
    return answer(
      error_response_from_code(
        "ACTIVE_COMPANY_CHANGED",
        gate_log,
        status=ACTIVE_COMPANY_CHANGED_STATUS,
        request_id=request_id,
        message_sv=ACTIVE_COMPANY_CHANGED_MESSAGE_SV,
        message_en=ACTIVE_COMPANY_CHANGED_MESSAGE_EN,
      )
    )

  # The permission shadow (api.companies.member_permissions.shadow): decide() beside the role gates below, told what
  # they did. It reads nothing and changes nothing. The door catalog keys requests by Accounted's /api paths.
  record_shadow = session_shadow(
    door=f"ext:{extension_id}{route.path}",
    method=method,
    pathname=f"/api{request.url.path}",
    company_id=str(company_id),
    user_id=str(user.id),
    role=resolved.role,
  )

  # Role gates the route declares, checked as with_route_context checks them, so a handler never repeats them:
  # require_admin asks the database's own owner/admin predicate, require_write refuses viewers. A write method refuses
  # viewers by default: only a route that declares viewer_may lets one through.
  if route.require_admin:
    if not await auth_service.is_company_admin(route_session, company_id):
      record_shadow(TodayOutcome("deny", code="ADMIN_REQUIRED", by="gate"))
      return answer(auth_service.company_admin_required_response(gate_log, request_id))
  elif route.require_write or (route.method != "GET" and not route.viewer_may):
    write_check = await auth_service.require_write_permission(route_session, user.id, company_id=company_id)
    if not write_check.ok:
      log.warn("extension call blocked: write permission denied", {"userId": str(user.id)})
      record_shadow(TodayOutcome("deny", code="WRITE_REQUIRED", by="gate"))
      return answer(write_check.response or error_response_from_code("FORBIDDEN", gate_log, request_id=request_id))

  # Paywall: an integration whose workspace is a paid service (EXTENSION_REQUIRED_CAPABILITY) is gated on EVERY
  # company-context route here, not just its paid steps. The skip_auth inbound webhook returned above is exempt by
  # construction (freeze-and-retain).
  required_capability = sectors.required_capability_for_extension_id(extension_id)
  if required_capability:
    blocked = await require_capability(route_session, company_id, required_capability)
    if blocked is not None:
      log.info("extension call blocked: capability required", {"capability": required_capability})
      return answer(blocked)

  # A route that starts new work in a package (a new webshop, till, bank or mail connection; package_doors) refuses
  # while the company has that package switched off or winding down, as with_route_context does. The door keys keep
  # Accounted's /api paths (DECISIONS tenancy.api.07).
  start_package = start_package_for_key(f"{method} /api/extensions/ext/{extension_id}{route.path}")
  if start_package:
    refusal = await package_start_refusal(route_session, company_id, start_package)
    if refusal is not None:
      log.info("extension call blocked: package off", {"packageId": refusal.package_id})
      return answer(
        error_response_from_code(
          refusal.code,
          gate_log,
          status=refusal.status,
          request_id=request_id,
          message_sv=refusal.message_sv,
          message_en=refusal.message_en,
          details=refusal.details,
        )
      )

  # Build context and dispatch. The second session door besides with_route_context: commits an integration makes
  # (inbox booking, supplier invoices) record the signed-in user as their actor, as there, and so do the audit rows of
  # its writes (the transaction context the audit triggers read). The request's ORM statements see only this
  # company's rows.
  await set_session_context(route_session, DBContext(user_id=user.id, company_id=company_id, actor_type="user"))
  scope_session(route_session, company_id)
  try:
    # Boolean(user.is_anonymous): Fortknox's users have no anonymous sign-in yet (onboarding's sandbox), so it is False.
    is_anonymous = bool(getattr(user, "is_anonymous", False))
    ctx = create_extension_context(route_session, str(user.id), str(company_id), extension_id, request_id, is_anonymous)
    response = await run_with_actor(CommitActor(type="user", user_id=user.id), lambda: route.handler(handler_request, ctx))
  finally:
    clear_scope(route_session)
  # A 403 from the handler is a check of its own after the gates passed.
  record_shadow(TodayOutcome("deny", code="HANDLER_FORBIDDEN", by="handler") if response.status_code == 403 else TodayOutcome("allow"))
  log.info(
    "extension call completed",
    {"durationMs": _ms(start), "status": response.status_code, "userId": str(user.id), "companyId": str(company_id)},
  )
  return answer(response)


# ── /extensions/{sector}/{slug}/data ─────────────────────────────────────────────────────────────────────────────


@router.get("/extensions/{sector}/{slug}/data")
@with_route_context("extension.data.get")
async def get_extension_data(request: Request, ctx: RouteContext, sector: str, slug: str) -> Response:
  extension_id = f"{sector}/{slug}"
  key = _search_param(request, "key")
  prefix = _search_param(request, "prefix")

  statement = f"SELECT {_COLUMNS} FROM extension_data WHERE company_id = :c AND extension_id = :e"
  params: dict[str, Any] = {"c": ctx.company_id, "e": extension_id}
  if key:
    statement += " AND key = :k"
    params["k"] = key
  elif prefix:
    # PostgREST's ilike reads `*` as the `%` wildcard.
    statement += " AND key ILIKE :p"
    params["p"] = f"{prefix}%".replace("*", "%")

  try:
    async with ctx.session.begin_nested():
      rows = (await ctx.session.execute(text(statement), params)).mappings().all()
  except SQLAlchemyError as e:
    return JSONResponse(_error_body(e), status_code=500)

  return JSONResponse({"data": [_row(r) for r in rows]})


@router.post("/extensions/{sector}/{slug}/data")
@with_route_context("extension.data.set", require_write=True)
async def set_extension_data(request: Request, ctx: RouteContext, sector: str, slug: str) -> Response:
  body = json_parse(await request.body())  # request.json(): NaN and Infinity are not JSON
  if body is None:
    # `const { key, value } = body` on null throws a TypeError (the wrapper's 500).
    raise TypeError("Cannot destructure property 'key' of 'body' as it is null.")
  key = body.get("key") if isinstance(body, dict) else None
  value = body.get("value", UNDEFINED) if isinstance(body, dict) else UNDEFINED

  if not truthy(key):
    # `!key` in JS: an array or object key is truthy and goes on to the upsert.
    return JSONResponse({"error": "key is required"}, status_code=400)

  extension_id = f"{sector}/{slug}"
  try:
    data = await _upsert(ctx, extension_id, key, value)
  except SQLAlchemyError as e:
    return JSONResponse(_error_body(e), status_code=500)

  return JSONResponse({"data": data})


@router.delete("/extensions/{sector}/{slug}/data")
@with_route_context("extension.data.delete", require_write=True)
async def delete_extension_data(request: Request, ctx: RouteContext, sector: str, slug: str) -> Response:
  key = _search_param(request, "key")
  if not key:
    return JSONResponse({"error": "key query parameter is required"}, status_code=400)

  extension_id = f"{sector}/{slug}"
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("DELETE FROM extension_data WHERE company_id = :c AND extension_id = :e AND key = :k"),
        {"c": ctx.company_id, "e": extension_id, "k": key},
      )
  except SQLAlchemyError as e:
    return JSONResponse(_error_body(e), status_code=500)

  return JSONResponse({"success": True})


# ── /extensions/catalog ──────────────────────────────────────────────────────────────────────────────────────────


@router.get("/extensions/catalog", summary="The extension registry the /extensions pages render", response_model=None)
async def extension_catalog(
  request: Request,
  route_session: DBSession,
  route_user: RouteUser,
  host: Annotated[str | None, Query(description="The host the SPA is served on (window.location.host)")] = None,
) -> Response:
  """The server half of Accounted's /extensions, /extensions/[sector] and /extensions/[sector]/[extension] pages,
  which read the registry at render: lib/extensions/sectors.ts's getAllExtensions(), the keys of
  _generated/workspace-map.tsx's WORKSPACES, and getRequestAppName(). The registry follows
  FORTKNOX_INTEGRATIONS_ENABLED, so the web app reads it here instead of shipping a copy. The host resolves as
  GET /dashboard/context resolves it: the SPA's, else x-forwarded-host, then host."""
  user = await require_route_user(route_session, route_user)
  if isinstance(user, Response):
    return private_no_store(user)
  if host is None:
    host = request.headers.get("x-forwarded-host")
  if host is None:
    host = request.headers.get("host") or ""
  body = {
    "extensions": sectors.get_all_extensions(),
    "workspaces": sorted(workspace_keys()),
    "appName": await get_request_app_name(host, session=route_session),
  }
  return private_no_store(JSONResponse(body))
