"""The mail extension's API routes (port of src/extensions/general/mail/index.ts), served by the /extensions/ext dispatcher at
/extensions/ext/mail/<path>: connect a mailbox (Gmail, read-only), list the connected ones, disconnect.

Accounted's callback was a same-origin route that read the session cookie. Here, as at the other integrations' callbacks,
Google redirects to the web app's page of the same path, which calls the route with the bearer and `Accept: application/json`
and follows the `{redirect}` it answers.
"""

from typing import Annotated, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.auth import google_revoke, oauth_flow_binding
from api.auth.callback_origin import resolve_callback_origin
from api.auth.service import require_write_permission
from api.common import route_context
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.zod import ZodModel, ZodValidationError, parse, uuid
from api.companies.permissions import is_company_member, user_is_company_admin
from api.companies.trusted_origin import resolve_trusted_app_origin
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.mail import connections, gmail_client, google_oauth
from api.mail.connect_gate import is_mail_connect_enabled
from api.mail.connections import SCOPE_MISSING
from api.mail.google_oauth import is_google_mail_configured, lacks_gmail_scope
from api.mail.token_crypto import OAuthState, create_oauth_flow, verify_oauth_state
from api.migration_providers.connect_routes import request_origin
from api.supplier_invoices.inbox_common import respond, unauthorized
from api.users.service import user_service

log = create_logger("mail-extension")


class ConnectionQuery(ZodModel):
  id: Annotated[str, uuid()]


def _error(message: str, status: int = 500) -> Response:
  return respond({"error": message}, status)


def _redirect(request: Request, url: str) -> Response:
  if "application/json" in request.headers.get("accept", "").lower():
    return JSONResponse({"redirect": url}, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
  return RedirectResponse(url, 307)


async def _refuse_viewer(ctx: ExtensionContext) -> Response | None:
  """Connecting a mailbox changes what feeds underlag into the books, so a viewer may not. Disconnecting has its own rule
  (remove_connection)."""
  check = await require_write_permission(ctx.session, UUID(ctx.user_id), company_id=UUID(ctx.company_id))
  return None if check.ok else check.response


async def _may_still_connect(session: AsyncSession, user_id: str, company_id: str) -> bool:
  """The start route's checks, repeated when Google redirects back: the connect gate, the company being visible to the person
  (an archived one is hidden), and their role in it."""
  if not is_mail_connect_enabled(company_id):
    return False
  if not await is_company_member(session, UUID(company_id), UUID(user_id)):
    return False
  writer = await require_write_permission(session, UUID(user_id), company_id=UUID(company_id))
  if not writer.ok:
    log.warn("mail consent completed by someone who may no longer connect", {"companyId": company_id})
  return writer.ok


# ── Connecting ────────────────────────────────────────────────────────────────────────────────────────────────────


async def start(request: Request, ctx: ExtensionContext | None) -> Response:
  """POST /oauth/start: the consent URL, returned rather than redirected to so the caller can open it in a deliberate,
  user-gesture tab."""
  if ctx is None:
    return unauthorized()
  if (refused := await _refuse_viewer(ctx)) is not None:
    return refused
  if not is_google_mail_configured():
    return _error("provider_not_configured", 400)
  # Withheld while Google's scope review is open; see api.mail.connect_gate.
  if not is_mail_connect_enabled(ctx.company_id):
    return _error("connect_disabled", 403)
  try:
    own_origin = request_origin(request)
    # The redirect URI stays canonical (registered with Google); the host the consent starts on (the app or a brand domain) is
    # sealed in the state for the callback to send the browser back to.
    started_on = await resolve_trusted_app_origin(own_origin, on_lookup_failure="canonical", session=ctx.session)
    flow = create_oauth_flow(ctx.user_id, ctx.company_id, started_on)
    client = google_oauth.google_mail_client(resolve_callback_origin(own_origin))
    return respond({"url": google_oauth.build_authorization_url(client, flow.state, flow.code_challenge)})
  except Exception as err:
    ctx.log.error("mail oauth start failed", err)  # noqa: TRY400 (the TS log line)
    return _error(error_message(err) or "Could not start OAuth")


async def callback(request: Request, _ctx: ExtensionContext | None) -> Response:
  """GET /oauth/callback (skip_auth): Google redirects here after consent. Registered in the Google console as an authorised
  redirect URI: the `mail` slug and this path are pinned and must never be renamed without re-registering."""
  given = request.query_params
  code, state = given.get("code"), given.get("state")
  verified = verify_oauth_state(state) if state else None
  origin = resolve_callback_origin(request_origin(request))
  # Google redirects to the canonical host, which carries no session for someone who started on a brand domain: every outcome
  # lands on the origin sealed in the state.
  settings_url = f"{(verified and verified.origin) or origin}/settings/mail"

  # The user declining is a normal outcome, not an error to shout about.
  if given.get("error"):
    return _redirect(request, f"{settings_url}?mail=denied")
  if not code or not state:
    return _redirect(request, f"{settings_url}?mail=invalid")
  if verified is None:
    return _redirect(request, f"{settings_url}?mail=expired")

  session: AsyncSession = request.state.async_session

  async def read_session_user_id() -> str | None:
    info = await route_context.request_user(request)
    return None if info is None else str((await user_service.get_or_create_by_sub(session, info.sub, info.email)).id)

  # The signed state proves the flow was started by its user for its company; it does not prove that the browser now finishing it
  # is that user. Without this check a victim lured into approving a Google consent someone else started would have THEIR mailbox
  # attached to that someone's company. Checked before the code exchange so a refused flow burns nothing.
  initiator = await oauth_flow_binding.require_flow_initiator(
    request, verified.user_id, read_session_user_id=read_session_user_id, flow="mail.oauth-callback", return_origin=verified.origin
  )
  if not initiator.ok:
    # No session: sign in and the callback re-runs with the same code and state. The login is on the host the consent started on,
    # where the session lives, so it forwards straight back into the callback there.
    if initiator.reason == "no_session" and initiator.response is not None:
      return _redirect(request, initiator.response.headers["location"])
    return _redirect(request, f"{settings_url}?mail=mismatch")

  # Up to ten minutes pass between the start and this redirect, so what the start route checked is checked again for the company
  # in the state.
  if not await _may_still_connect(session, verified.user_id, verified.company_id):
    return _redirect(request, f"{settings_url}?mail=failed")

  try:
    return _redirect(request, f"{settings_url}?mail={await _finish(session, verified, code, origin)}")
  except Exception:
    return _redirect(request, f"{settings_url}?mail=failed")


async def _finish(session: AsyncSession, verified: OAuthState, code: str, origin: str) -> str:
  """Redeem the code and save the grant; the outcome for `?mail=`."""
  # Both OAuth legs send the redirect URI registered with Google.
  tokens = await google_oauth.exchange_code_for_tokens(google_oauth.google_mail_client(origin), code, verified.code_verifier)
  # What Google granted decides, not what was asked for: its consent screen lets a person untick Gmail and still approve. Nothing
  # is saved, and the unused grant is revoked so it does not linger in the person's Google account.
  if lacks_gmail_scope(tokens.scopes):
    revocation = await google_revoke.revoke_google_token(tokens.access_token if tokens.refresh_token is None else tokens.refresh_token)
    log.info("refused a mail grant without the gmail scope", {"revocation": revocation.outcome, "status": revocation.status})
    return SCOPE_MISSING
  if not tokens.refresh_token:
    return "no_refresh_token"
  email = await gmail_client.get_mailbox_address(tokens.access_token)
  if not email:
    # Without the address we cannot tell two grants apart, and the unique key depends on it.
    return "no_address"
  await connections.save_connection(
    session,
    company_id=UUID(verified.company_id),
    user_id=UUID(verified.user_id),
    provider="gmail",
    email_address=email,
    refresh_token=tokens.refresh_token,
    access_token=tokens.access_token,
    expires_at=tokens.expires_at,
    scopes=tokens.scopes,
  )
  return "connected"


# ── The connected mailboxes ───────────────────────────────────────────────────────────────────────────────────────


async def list_connections(_request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /connections: what this company has connected, never tokens. `connectEnabled` says whether it may start a NEW consent
  right now; listing and disconnecting existing mailboxes never depend on it."""
  if ctx is None:
    return unauthorized()
  data: dict[str, Any] = {
    "connections": await connections.list_connections(ctx.session, UUID(ctx.company_id)),
    "configured": is_google_mail_configured(),
    "connectEnabled": is_mail_connect_enabled(ctx.company_id),
  }
  return respond({"data": data})


async def remove_connection(request: Request, ctx: ExtensionContext | None) -> Response:
  """DELETE /connections?id=. Disconnecting only ever reduces access, so the person whose grant it is may always do it, whatever
  their role now. Anyone else needs to run the company: a colleague's mailbox is not a plain member's to cut off."""
  if ctx is None:
    return unauthorized()
  given = request.query_params.get("id")
  if not given:
    return _error("missing_id", 400)
  try:
    connection_id = UUID(parse(ConnectionQuery, {"id": given}).id)
  except ZodValidationError:
    return _error("invalid_id", 400)
  company_id, user_id = UUID(ctx.company_id), UUID(ctx.user_id)
  owner = await connections.find_connection_owner(ctx.session, company_id, connection_id)
  if owner is None:
    return _error("not_found", 404)
  if owner.connected_by != user_id and not await user_is_company_admin(ctx.session, company_id, user_id):
    return _error("disconnect_not_allowed", 403)
  await connections.disconnect(ctx.session, company_id, connection_id, user_id)
  return respond({"data": {"disconnected": True}})


mail_extension = Extension(
  id="mail",
  name="Brevlådor",
  version="0.1.0",
  sector="general",
  api_routes=[
    ApiRouteDefinition(method="POST", path="/oauth/start", handler=start),
    ApiRouteDefinition(method="GET", path="/oauth/callback", handler=callback, skip_auth=True),
    ApiRouteDefinition(method="GET", path="/connections", handler=list_connections),
    # The handler decides the role: the grant's owner may always take their own access away, anyone else needs owner or admin.
    ApiRouteDefinition(method="DELETE", path="/connections", handler=remove_connection, viewer_may=True),
  ],
)
