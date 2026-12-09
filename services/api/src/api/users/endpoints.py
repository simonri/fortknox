"""User-scoped preference routes (ports of src/app/api/user/{locale,preferences,profile,ui-state}/route.ts).

No company context exists or is needed, so they authenticate with require_auth directly (MFA still enforced on
hosted), as Accounted's routes called requireAuth. Bodies and statuses are Accounted's.
"""

from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid_identity import router as auth_bankid_identity_router
from api.auth.callback import router as auth_callback_router
from api.auth.cookie_options import http_only_cookie_options, request_protocol_from_headers
from api.auth.email_hook import router as auth_email_hook_router
from api.auth.logout import router as auth_logout_router
from api.auth.require_auth import OptionalUserInfo, require_auth
from api.auth.session_endpoints import get_heartbeat, post_heartbeat
from api.auth.session_gate import SESSION_GATE_PATH, post_session_gate
from api.auth.session_routes import router as auth_session_router
from api.auth.session_timeout import session_timeout_store
from api.auth.signup import router as auth_flow_router
from api.common.error_messages import get_error_message
from api.common.errors import error_response
from api.common.js_json import json_parse
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import safe_parse, zod_output
from api.companies.start_page import stored_start_pages
from api.postgres import DBSession
from api.users.account import delete_account, set_password
from api.users.account_email import change_email
from api.users.deleted_companies import router as deleted_companies_router
from api.users.identity_sync import sync_full_name
from api.users.schemas import AnalyticsConsentBody, LocaleBody, PreferencesBody, ProfileBody, UiStateBody
from api.workspace import legal

log = structlog.get_logger("user/profile")
consent_log = structlog.get_logger("api/user/analytics-consent")

router = APIRouter(tags=["user"])

LOCALE_COOKIE = "gnubok-locale"

_NOT_JSON = object()


async def _json(request: Request) -> Any:
  try:
    return json_parse(await request.body())
  except (ValueError, RecursionError):
    return _NOT_JSON


def _has_null(value: Any) -> bool:
  """None of these schemas accepts null anywhere (Zod's .optional() is not .nullable())."""
  if value is None:
    return True
  if isinstance(value, dict):
    return any(_has_null(v) for v in value.values())
  if isinstance(value, list):
    return any(_has_null(v) for v in value)
  return False


def _bad(message: str) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=400)


async def _upsert_preferences(session: AsyncSession, user_id: Any, values: dict[str, Any]) -> None:
  """INSERT ... ON CONFLICT (user_id) DO UPDATE of exactly the given columns: one atomic write."""
  columns = ", ".join(values)
  params = ", ".join(f":{c}" for c in values)
  updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in values)
  statement = text(f"INSERT INTO user_preferences (user_id, {columns}) VALUES (:user_id, {params}) ON CONFLICT (user_id) DO UPDATE SET {updates}")
  if "ui_state" in values:
    statement = statement.bindparams(_ui_state_param())
  async with session.begin_nested():
    await session.execute(statement, {"user_id": user_id, **values})


def _ui_state_param() -> Any:
  from sqlalchemy import bindparam

  return bindparam("ui_state", type_=JSONB)


@router.post("/user/locale", summary="Set the UI language")
async def set_locale(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  body = await _json(request)
  if body is _NOT_JSON:
    return _bad("Invalid JSON body")
  parsed = safe_parse(LocaleBody, body)
  if not parsed.success:
    return _bad("Invalid locale")
  locale = parsed.data.locale

  try:
    await _upsert_preferences(session, auth.user.id, {"locale": locale})
  except Exception:
    return JSONResponse({"error": "Could not save language preference"}, status_code=500)

  response = JSONResponse({"data": {"locale": locale}})
  # Accounted made it HttpOnly (only its server reads it). The SPA reads it from document.cookie (i18n/config.ts),
  # so it stays readable here; the attributes are otherwise the HttpOnly helper's (DECISIONS 2026-12-05).
  options = http_only_cookie_options(60 * 60 * 24 * 365, request_protocol_from_headers(request.headers))
  response.set_cookie(LOCALE_COOKIE, locale, path=options["path"], samesite=options["same_site"], secure=options["secure"], max_age=options.get("max_age"))
  return response


@router.get("/user/preferences", summary="Get the user's UI preferences")
async def get_preferences(session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  row = (
    await session.execute(text("SELECT hide_assistant_fab, auto_logout, ui_state FROM user_preferences WHERE user_id = :u"), {"u": auth.user.id})
  ).one_or_none()
  ui_state = row.ui_state if row and isinstance(row.ui_state, dict) else {}
  return JSONResponse(
    {
      "data": {
        "hide_assistant_fab": bool(row.hide_assistant_fab) if row else False,
        "auto_logout": bool(row.auto_logout) if row else False,
        # Read here so the settings row has one place to ask; written through /user/ui-state, where it is stored.
        "support_fab_hidden": ui_state.get("support_fab_hidden") is True,
        # Startsida per company, for the settings row: written through /user/ui-state like support_fab_hidden.
        "start_page": stored_start_pages(ui_state.get("start_page")),
      }
    }
  )


@router.patch("/user/preferences", summary="Update the user's UI preferences")
async def patch_preferences(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  body = await _json(request)
  if body is _NOT_JSON:
    return _bad("Invalid JSON body")
  parsed = safe_parse(PreferencesBody, body) if not _has_null(body) else None
  if parsed is None or not parsed.success or not parsed.data.model_fields_set:
    return _bad("Invalid preferences")
  data = zod_output(parsed.data)

  try:
    await _upsert_preferences(session, auth.user.id, data)
  except Exception as e:
    return JSONResponse({"error": get_error_message(e, context="settings", status_code=500)}, status_code=500)

  if "auto_logout" in data:
    # The timeout state caches the opt-in: clearing it re-mints on the next request, so the change takes effect now.
    await session_timeout_store.clear_user(str(auth.user.id))

  return JSONResponse({"data": data})


@router.get("/user/analytics-consent", summary="The user's choice about product analytics in the browser")
async def get_analytics_consent(session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  """Port of src/app/api/user/analytics-consent/route.ts: null until the person was asked. Browser-only
  (session-route-parity: ui-only): consent is never given by an agent."""
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  try:
    async with session.begin_nested():
      row = (
        await session.execute(text("SELECT analytics_consent, analytics_consent_at FROM user_preferences WHERE user_id = :u"), {"u": auth.user.id})
      ).one_or_none()
  except Exception as e:
    return error_response(e, consent_log)
  decided_at = row.analytics_consent_at if row else None
  return JSONResponse({"data": {"granted": row.analytics_consent if row else None, "decided_at": decided_at.isoformat() if decided_at is not None else None}})


@router.put("/user/analytics-consent", summary="Record the user's choice about product analytics")
async def put_analytics_consent(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  try:
    body = await validate_body(request, AnalyticsConsentBody)
  except ValidationFailed as failed:
    return failed.response

  try:
    async with session.begin_nested():
      await legal.store_analytics_consent(session, auth.user.id, body.granted)
  except Exception as e:
    return error_response(e, consent_log)
  return JSONResponse({"data": {"granted": body.granted}})


@router.post("/user/profile", summary="Set the user's display name")
async def set_profile(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None and auth.info is not None

  body = await _json(request)
  if body is _NOT_JSON:
    return _bad("Invalid JSON body")
  parsed = safe_parse(ProfileBody, body)
  if not parsed.success:
    return _bad("Invalid name")
  full_name = parsed.data.full_name.strip()
  if not full_name:
    return _bad("Invalid name")

  # Source of truth: profiles.full_name (the account menu, greetings, the agent context, AGI/KU contact person).
  try:
    async with session.begin_nested():
      await session.execute(text("UPDATE profiles SET full_name = :n WHERE id = :u"), {"n": full_name, "u": auth.user.id})
  except Exception:
    return JSONResponse({"error": "Could not save name"}, status_code=500)

  # Best-effort: keep the identity provider's user_metadata.full_name in step.
  try:
    await sync_full_name(auth.info.sub, full_name)
  except Exception as e:
    log.warning("user_metadata full_name sync failed (non-blocking)", error=repr(e))

  return JSONResponse({"data": {"full_name": full_name}})


@router.post("/user/ui-state", summary="Merge the user's UI state")
async def set_ui_state(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  body = await _json(request)
  if body is _NOT_JSON:
    return _bad("Invalid JSON body")
  parsed = safe_parse(UiStateBody, body) if not _has_null(body) else None
  if parsed is None or not parsed.success:
    return _bad("Invalid ui_state payload")

  # Read-merge-write: last write wins per key (cosmetic state; concurrent tabs converge on the next read).
  existing = (await session.execute(text("SELECT ui_state FROM user_preferences WHERE user_id = :u"), {"u": auth.user.id})).scalar_one_or_none()
  current: dict[str, Any] = existing if isinstance(existing, dict) else {}
  patch = zod_output(parsed.data)
  # The retired keys are validated above and never written.
  for retired in ("shell", "nav_collapsed", "nav_folds"):
    patch.pop(retired, None)
  merged: dict[str, Any] = {**current, **patch}
  for key in ("create_mode", "agent_panel", "trial_expired_ack", "first_thing_closed", "hem_questions_passed", "setup_skipped", "start_page"):
    if key in patch:
      merged[key] = {**(current.get(key) or {}), **patch[key]}

  try:
    await _upsert_preferences(session, auth.user.id, {"ui_state": merged})
  except Exception:
    return JSONResponse({"error": "Could not save UI preferences"}, status_code=500)

  return JSONResponse({"data": {"ui_state": merged}})


# The session heartbeat (/auth/heartbeat) is a user-scoped auth route too; it is registered here so the app mounts one
# router of user-scoped routes at Accounted's paths minus /api.
router.add_api_route("/auth/heartbeat", get_heartbeat, methods=["GET"], summary="Session timeout state", tags=["auth"])
router.add_api_route("/auth/heartbeat", post_heartbeat, methods=["POST"], summary="Record activity and return the session timeout state", tags=["auth"])
# The auth session gate's page branches (src/lib/supabase/middleware.ts) for a navigation the web app is about to make.
router.add_api_route(SESSION_GATE_PATH, post_session_gate, methods=["POST"], summary="Session gate verdict for a page navigation", tags=["auth"])

# Account deletion and the password write path (api.users.account), user-scoped like the routes above.
router.add_api_route("/account/delete", delete_account, methods=["POST"], summary="Delete the caller's account", tags=["account"])
router.add_api_route("/account/password", set_password, methods=["POST"], summary="Set or change the caller's password", tags=["account"])

# The anonymous auth routes (signup, password reset), the post-login/auth-mail routes and the session's own AAL1 routes
# (/auth/me, /auth/mfa; api.auth), the user's own BankID identity, and the deleted companies' archives
# (api.users.deleted_companies). Registered route by route (not include_router) so they are this module's own routes,
# like the heartbeat above.
for _auth_router in (
  auth_flow_router,
  auth_email_hook_router,
  auth_callback_router,
  auth_logout_router,
  auth_session_router,
  auth_bankid_identity_router,
  deleted_companies_router,
):
  for _route in _auth_router.routes:
    if isinstance(_route, APIRoute):
      router.add_api_route(_route.path, _route.endpoint, methods=sorted(_route.methods or ()), summary=_route.summary, tags=list(_route.tags))
router.add_api_route("/account/email", change_email, methods=["POST"], summary="Request a login-address change", tags=["account"])
