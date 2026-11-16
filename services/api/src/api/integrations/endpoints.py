"""Integration routes: per-company key/value data and settings, and the dispatcher for integration-declared API routes.

Ports of src/app/api/extensions/[sector]/[slug]/data/route.ts (GET/POST/DELETE /extensions/{sector}/{slug}/data),
src/app/api/extensions/[sector]/[slug]/settings/route.ts (GET/PATCH /extensions/{sector}/{slug}/settings) and
src/app/api/extensions/ext/[...path]/route.ts (/extensions/ext/{extension_id}/{route path}, every method). Plus
GET /extensions/catalog, the registry the three /extensions pages read at render (integrations_core.web.01).

The data and settings routes key their rows by `<sector>/<slug>`, unlike the context factory, which keys them by the
bare extension id. Their upserts name `(user_id, extension_id, key)` as the conflict target, which no longer matches
a unique constraint (the multi-tenant refactor moved it to `(company_id, extension_id, key)`): Postgres refuses the
statement (42P10) and the route answers 500 with the mapped message, as Accounted did. Kept (PLAN 1, decision 1);
see FOLLOWUPS.

Importing this module loads the configured integrations into the registry, as the dispatcher's route.ts called
ensureInitialized() at module load.
"""

import time
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.auth.require_auth import require_auth
from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.common.error_messages import get_error_message
from api.common.http import private_no_store
from api.common.js_error import UNDEFINED, truthy
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.logger import create_logger
from api.common.route_context import RouteContext, bearer_request_user, with_route_context
from api.companies.branding import get_request_app_name
from api.companies.capabilities import require_capability
from api.companies.context import require_company_id
from api.companies.http import RouteUser
from api.companies.http import require_auth as require_route_user
from api.companies.scoping import clear_scope, scope_session
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.integrations import sectors
from api.integrations.catalog import workspace_keys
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


def _js_spread(value: Any) -> dict[str, Any]:
  """The own enumerable properties `{...value}` copies: an object's entries, an array's or a string's indices; nothing
  for null, numbers and booleans."""
  if isinstance(value, dict):
    return dict(value)
  if isinstance(value, list | str):
    return {str(i): item for i, item in enumerate(value)}
  return {}


def _text_column(value: Any) -> str:
  """A JSON body value bound to a text column the way PostgREST coerced it: a string as is, anything else as JSON."""
  return value if isinstance(value, str) else js_stringify(value)


_COLUMNS = "id, user_id, extension_id, key, value, created_at, updated_at, company_id"

# The PostgREST upsert of the TS: conflict target (user_id, extension_id, key), every sent column updated.
_UPSERT = f"""
  INSERT INTO extension_data (user_id, company_id, extension_id, key{{value_column}})
  VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :e, :k{{value_bind}})
  ON CONFLICT (user_id, extension_id, key)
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


async def _settings_value(ctx: RouteContext, extension_id: str) -> Any:
  """The stored `settings` value, or UNDEFINED when there is no row (`.single()` returned null data)."""
  try:
    async with ctx.session.begin_nested():
      rows = (
        await ctx.session.execute(
          text("SELECT value FROM extension_data WHERE company_id = :c AND extension_id = :e AND key = 'settings'"),
          {"c": ctx.company_id, "e": extension_id},
        )
      ).all()
  except SQLAlchemyError:
    return UNDEFINED
  return rows[0][0] if len(rows) == 1 else UNDEFINED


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


def decorate_response(response: Response, request_id: str) -> Response:
  """Make the inbound request findable in the logs by id:

  1. set the `X-Request-Id` header if missing
  2. for a JSON error envelope (`{"error": {"code", ...}}`) that came back without a requestId, inject one into the
     body so the toast can show `Felreferens: req_...`

  Non-JSON responses (HTML for OAuth callbacks, file downloads) only get the header."""
  if "x-request-id" not in response.headers:
    response.headers["X-Request-Id"] = request_id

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
  """Catch-all for integration-declared API routes: /extensions/ext/{extension_id}/{...route path}, e.g.
  POST /extensions/ext/mcp-server/mcp -> the mcp-server integration's POST /mcp.

  Looks the integration up in the registry, applies its feature flag, matches method and path pattern (path params
  become `_<name>` query params), then authenticates (unless the route skips auth), resolves the company (unless it
  skips the company context), applies the paywall, and calls the handler with an ExtensionContext."""
  request_id = generate_request_id()
  start = time.perf_counter()
  segments = [s for s in path.split("/") if s]

  if not segments:
    return decorate_response(JSONResponse({"error": "Invalid extension route"}, status_code=400), request_id)

  extension_id, *rest = segments
  route_path = "/" + "/".join(rest)
  method = request.method

  log = dispatcher_log.child({"requestId": request_id, "extensionId": extension_id, "routePath": route_path, "method": method})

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

  # The two flags are mutually exclusive: skip_auth already implies no company, and a maintainer who meant "auth
  # required, no company" but also wrote skip_auth would silently drop the auth requirement. Fail loudly.
  if matched_route.skip_auth and matched_route.skip_company_context:
    log.error("route misconfigured: skipAuth + skipCompanyContext are mutually exclusive", None)
    return decorate_response(JSONResponse({"error": "Route misconfigured"}, status_code=500), request_id)

  # skip_auth routes (OAuth callbacks, inbound webhooks): no user auth, no capability gate; dispatch immediately.
  if matched_route.skip_auth:
    response = await matched_route.handler(_with_path_params(request, extracted_params), None)
    log.info("extension call completed", {"durationMs": _ms(start), "status": response.status_code})
    return decorate_response(response, request_id)

  # requireAuth: the user, and on hosted the MFA (AAL2) step-up. This dispatcher is the single chokepoint for the
  # whole enabled-integration surface, so the step-up here covers all of it.
  auth = await require_auth(route_session, route_user)
  if auth.error is not None or auth.user is None:
    return decorate_response(auth.error or JSONResponse({"error": "Unauthorized"}, status_code=401), request_id)
  user = auth.user

  handler_request = _with_path_params(request, extracted_params)

  # Authenticated routes that run before a company exists (TIC /lookup during onboarding) dispatch without a context.
  if matched_route.skip_company_context:
    response = await matched_route.handler(handler_request, None)
    log.info("extension call completed", {"durationMs": _ms(start), "status": response.status_code, "userId": str(user.id)})
    return decorate_response(response, request_id)

  company_id = await require_company_id(route_session, user.id)

  # Paywall: an integration whose workspace is a paid service (EXTENSION_REQUIRED_CAPABILITY, e.g. the AI-only
  # invoice-inbox) is gated on EVERY company-context route here. The skip_auth inbound webhook returned above is
  # exempt by construction (freeze-and-retain).
  required_capability = sectors.required_capability_for_extension_id(extension_id)
  if required_capability:
    blocked = await require_capability(route_session, company_id, required_capability)
    if blocked is not None:
      log.info("extension call blocked: capability required", {"capability": required_capability})
      return decorate_response(blocked, request_id)

  # The transaction context the audit triggers read, and the company scope of the request's ORM statements.
  await set_session_context(route_session, DBContext(user_id=user.id, company_id=company_id, actor_type="user"))
  scope_session(route_session, company_id)
  try:
    ctx = create_extension_context(route_session, str(user.id), str(company_id), extension_id, request_id)
    response = await matched_route.handler(handler_request, ctx)
  finally:
    clear_scope(route_session)
  log.info(
    "extension call completed",
    {"durationMs": _ms(start), "status": response.status_code, "userId": str(user.id), "companyId": str(company_id)},
  )
  return decorate_response(response, request_id)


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


# ── /extensions/{sector}/{slug}/settings ─────────────────────────────────────────────────────────────────────────


@router.get("/extensions/{sector}/{slug}/settings")
@with_route_context("extension.settings.get")
async def get_extension_settings(ctx: RouteContext, sector: str, slug: str) -> Response:
  value = await _settings_value(ctx, f"{sector}/{slug}")
  return JSONResponse({"data": {} if value is UNDEFINED or value is None else value})


@router.patch("/extensions/{sector}/{slug}/settings")
@with_route_context("extension.settings.update", require_write=True)
async def update_extension_settings(request: Request, ctx: RouteContext, sector: str, slug: str) -> Response:
  body = json_parse(await request.body())  # request.json(): NaN and Infinity are not JSON
  extension_id = f"{sector}/{slug}"

  # Get existing settings and merge
  existing = await _settings_value(ctx, extension_id)
  merged_settings = {**_js_spread({} if existing is UNDEFINED or existing is None else existing), **_js_spread(body)}

  try:
    data = await _upsert(ctx, extension_id, "settings", merged_settings)
  except SQLAlchemyError as e:
    return JSONResponse(_error_body(e), status_code=500)

  return JSONResponse({"data": data["value"]})


# ── /extensions/catalog ──────────────────────────────────────────────────────────────────────────────────────────


@router.get("/extensions/catalog", summary="The sector and extension registry the /extensions pages render", response_model=None)
async def extension_catalog(
  request: Request,
  route_session: DBSession,
  route_user: RouteUser,
  host: Annotated[str | None, Query(description="The host the SPA is served on (window.location.host)")] = None,
) -> Response:
  """The server half of Accounted's /extensions, /extensions/[sector] and /extensions/[sector]/[extension] pages,
  which read the registry at render: lib/extensions/sectors.ts's SECTORS, the keys of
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
    "sectors": sectors.sectors(),
    "workspaces": sorted(workspace_keys()),
    "appName": await get_request_app_name(host, session=route_session),
  }
  return private_no_store(JSONResponse(body))
