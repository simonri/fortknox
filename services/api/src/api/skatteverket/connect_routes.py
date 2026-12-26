"""The BankID connection's own routes: /authorize, /status and /disconnect (src/extensions/general/skatteverket/index.ts). The
provider's redirect back is oauth_callback.py."""

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.invoicer_role import is_invoicer_role
from api.auth.oauth_flows import create_oauth_flow, new_oauth_flow_id, purge_expired_oauth_flows, resolve_oauth_origin
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.companies.entitlement_keys import CAPABILITY
from api.companies.entitlements import is_membership_active
from api.integrations.types import ExtensionContext
from api.mcp.service import skatteverket_connector_mode
from api.settings import settings
from api.skatteverket import route_support
from api.skatteverket.api_client import get_skatteverket_environment
from api.skatteverket.connector_mode import start_connector_authorization
from api.skatteverket.oauth import build_authorize_url, generate_pkce_pair
from api.skatteverket.oauth_hop import browser_request, for_caller, redirect
from api.skatteverket.resolve_auth import has_ombud_read_access
from api.skatteverket.route_support import json_answer, query_param
from api.skatteverket.session_lifetime import is_skv_session_refreshable
from api.skatteverket.skattekonto_sync import SKATTEKONTO_UNAVAILABLE_KEY
from api.skatteverket.token_store import delete_tokens, get_token_health, get_tokens, keep_written

log = create_logger("skatteverket")

CALLBACK_PATH = "/extensions/ext/skatteverket/callback"

_COMPANY_REFUSED = "Länken gäller ett företag som du inte kan ansluta med det konto du är inloggad med. Logga in med rätt konto och öppna länken igen."


def with_query_param(path: str, key: str, value: str) -> str:
  return f"{path}{'&' if '?' in path else '?'}{key}={quote(value, safe="!*'()")}"


def in_app_path(path: str | None) -> str | None:
  """`return_to` only when it stays in the app: never another host (`//evil.example`)."""
  return path if path and path.startswith("/") and not path.startswith("//") else None


def _callback_url() -> str:
  """The redirect_uri registered with Skatteverket, where changes are slow: SKV_OAUTH_BASE_URL pins it to another host than the
  app's. Unset on a self-hosted instance."""
  base = settings.SKV_OAUTH_BASE_URL or settings.FRONTEND_BASE_URL or "http://localhost:3000"
  return f"{base}{CALLBACK_PATH}"


@dataclass(frozen=True, slots=True)
class _CompanyRefusal:
  status: int
  message: str


async def _connect_company(ctx: ExtensionContext, requested: str | None) -> str | _CompanyRefusal:
  """The company a connect is for: the one the link names (an agent's link names the company it was asked about, crm#1622), else the
  active one. A named company passes the gates the dispatcher puts on the active one."""
  if requested is None or requested == ctx.company_id:
    return ctx.company_id
  if not is_uuid(requested):
    return _CompanyRefusal(400, _COMPANY_REFUSED)
  try:
    async with ctx.session.begin_nested():
      result = await ctx.session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": requested, "u": ctx.user_id})
      role = result.scalar_one_or_none()
  except DBAPIError:
    return _CompanyRefusal(500, "Behörighetskontroll misslyckades.")
  if not role or is_invoicer_role(role) or not await is_membership_active(ctx.session, requested, role):
    return _CompanyRefusal(403, _COMPANY_REFUSED)
  return requested


async def authorize(request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /authorize?return_to&company_id: record the flow and send the browser to Skatteverket's BankID login."""
  if ctx is None:
    raise RuntimeError("Skatteverket's routes run in a company context")
  return for_caller(request, await _authorize(request, ctx))


async def _authorize(request: Request, ctx: ExtensionContext) -> Response:
  return_to = in_app_path(query_param(request, "return_to"))
  # Where the opener tab and the session are, so where the callback finishes the flow.
  origin = await resolve_oauth_origin(browser_request(request))
  requested = query_param(request, "company_id")
  target = await _connect_company(ctx, requested)
  if isinstance(target, _CompanyRefusal):
    if return_to:
      return redirect(f"{origin}{with_query_param(return_to, 'skv_error', target.message)}")
    return JSONResponse({"error": target.message}, target.status)
  if requested is not None:
    # The page names the company the session was stored for; the active company is never switched here.
    return_to = with_query_param(return_to or "/settings/skatteverket", "skv_company", target)

  blocked = await route_support.require_capability(ctx.session, target, CAPABILITY.skatteverket)
  if blocked:
    return blocked

  state, redirect_uri, connector_state = new_oauth_flow_id(), _callback_url(), None
  # Always sent: some of Skatteverket's client configurations issue tokens revoked on use without PKCE.
  pkce = generate_pkce_pair()
  connector = skatteverket_connector_mode()
  if connector:
    # The broker's redirect_uri is the one Skatteverket saw, so the exchange repeats it; the hosted callback bounces the browser
    # back to this instance's own.
    try:
      started = await start_connector_authorization(connector, company_ref=target, return_url=redirect_uri, state=state, code_challenge=pkce["challenge"])
    except Exception as err:
      log.error("connector authorize-url failed", err, {"companyId": target})  # noqa: TRY400 - create_logger's error
      message = "Kunde inte starta Skatteverket-anslutningen via connectorn. Kontrollera FORTKNOX_CONNECTOR_KEY och anslutningsläget på /api/connector/status."
      return JSONResponse({"error": message}, 502)
    authorize_url, redirect_uri, connector_state = started["authorizeUrl"], started["redirectUri"], started["connectorState"]
  else:
    authorize_url = build_authorize_url(redirect_uri, state, code_challenge=pkce["challenge"])

  # Swept here rather than in a cron: the set is tiny.
  try:
    async with ctx.session.begin_nested():
      await purge_expired_oauth_flows(ctx.session)
  except Exception as err:
    log.warn("oauth flow purge failed", {"error": str(err)})
  await create_oauth_flow(
    ctx.session,
    id=state,
    kind="skatteverket",
    company_id=target,
    user_id=ctx.user_id,
    origin=origin,
    redirect_uri=redirect_uri,
    code_verifier=pkce["verifier"],
    connector_state=connector_state,
    return_to=return_to,
  )
  await keep_written(ctx.session)
  return redirect(authorize_url)


async def connection_status(request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /status. `connected` is this user's own BankID connection, which signing needs; `ombud` that the company's reads run on the
  ombud grant, so the reconnect prompts stand down."""
  if ctx is None:
    raise RuntimeError("Skatteverket's routes run in a company context")
  tokens = await get_tokens(ctx.session, ctx.user_id, ctx.company_id)
  try:
    ombud = await has_ombud_read_access(ctx.session, ctx.company_id)
  except Exception:
    ombud = False
  deployment = {"environment": get_skatteverket_environment(), "disabled": settings.SKATTEVERKET_DISABLED.lower() == "true"}
  if tokens is None:
    return json_answer({"connected": False, "ombud": ombud, **deployment})

  expires_at = datetime.fromtimestamp(tokens.expires_at / 1000, UTC)
  # The refresh token dies 65 minutes after issue; a stored one past that is not "can refresh".
  can_refresh = is_skv_session_refreshable(expires_at=expires_at, has_refresh_token=tokens.refresh_token is not None, refresh_count=tokens.refresh_count)
  health = await get_token_health(ctx.session, ctx.user_id, ctx.company_id)
  # Skatteverket's last answer when it would not hand the skattekonto over (no account yet, person not authorized), so the panel
  # says so instead of the hourly sync failing silently.
  try:
    unavailable = await ctx.settings.get(SKATTEKONTO_UNAVAILABLE_KEY)
  except Exception as err:
    log.warn("skattekonto unavailable state unreadable", err)
    unavailable = None
  seen = isinstance(unavailable, dict) and unavailable.get("reason")
  return json_answer(
    {
      "connected": True,
      "ombud": ombud,
      "expired": tokens.expires_at < time.time() * 1000,
      "canRefresh": can_refresh,
      "needsReconsent": bool(health) and health["status"] == "needs_reconsent",
      "lastErrorCode": health["last_error_code"] if health else None,
      "skattekontoUnavailable": {key: unavailable.get(key) for key in ("reason", "since", "checkedAt")} if seen else None,
      "scope": tokens.scope,
      "expiresAt": expires_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
      **deployment,
    }
  )


async def disconnect(_request: Request, ctx: ExtensionContext | None) -> Response:
  """POST /disconnect: the caller's own token only, which anyone may always take away."""
  if ctx is None:
    raise RuntimeError("Skatteverket's routes run in a company context")
  await delete_tokens(ctx.session, ctx.user_id, ctx.company_id)
  return JSONResponse({"success": True})
