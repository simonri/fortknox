"""Connecting a previous bookkeeping system: POST /connect, POST /submit-token, GET /callback, POST /accept and DELETE
/disconnect of the arcim-migration integration (port of src/extensions/general/arcim-migration/index.ts).

The OAuth callback is a browser navigation from the provider and carries no bearer. As for the bank callback (DECISIONS
banking gate), the provider redirects to the web app's page of the same path, which calls this route with the bearer
and `Accept: application/json`; the route then answers the redirect or the outcome as JSON and the page does what the
TS popup's inline script did. A plain navigation still gets the popup page and the 302.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.accounts.ops import attempt
from api.auth import oauth_flow_binding
from api.auth.proxy import _form_encode
from api.common import route_context
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.js_json import js_stringify
from api.common.security.csp import request_csp_nonce
from api.common.structured_errors import get_error_entry
from api.common.whatwg_url import url_origin
from api.companies import branding
from api.companies.standalone_page import PopupOutcomePage, render_popup_outcome_page
from api.integrations.types import ExtensionContext
from api.migration_providers import provider_client
from api.migration_providers.company_mismatch import company_mismatch_messages
from api.migration_providers.lundify import build_lundify_activation_url, get_bjorn_lunden_activation_key
from api.migration_providers.provider_catalog import MIGRATION_PROVIDERS, MigrationProviderInfo, missing_token_credential
from api.migration_providers.provider_client import ConsentNotFoundError, ProviderCompanyMismatchError, ProviderTokenInvalidError
from api.migration_providers.provider_errors import fortnox_login_licence_refusal, is_missing_license_error
from api.migration_providers.route_common import module_log, read_body, response_log
from api.settings import settings
from api.users.service import user_service

CALLBACK_PATH = "/extensions/ext/arcim-migration/callback"

# The one answer the unauthenticated callback gives for every state failure: telling them apart would turn it into a
# probe for other tenants' consent ids.
STATE_REJECTED_MESSAGE = "Ingen giltig migrationssession hittades. Starta om anslutningen."

# A valid state reached the callback but the browser carries no session. A callback with a code has spent the state by
# then and a cancelled one has nothing to finish, so there is nothing to resume after a login.
SESSION_MISSING_MESSAGE = "Ingen inloggad session hittades i det här fönstret. Logga in och starta om anslutningen."

# access_denied: the customer pressed cancel at the provider. The callback flags it so the wizard can count a cancel
# apart from a provider error; matched on this sentence because the white-label handoff carries only the text.
OAUTH_CANCELLED_MESSAGE = "Du avbröt anslutningen i leverantörens inloggning. Försök igen om du vill koppla kontot."

# error_missing_license on a first connect: the Fortnox company the customer logged in to lacks the licence a requested
# scope needs.
FORTNOX_SCOPE_LICENCE_MESSAGE = (
  "Fortnox nekade anslutningen: Fortnox-företaget du loggade in på saknar licens för något som Fortknox läser vid flytten. "
  + "Flytten läser bokföring, kunder, leverantörer och fakturor och kräver licenserna Bokföring och Kundfaktura (eller Order) i Fortnox. "
  + "Har du flera företag i Fortnox: anslut igen och välj det företag som ska flyttas. "
  + "Saknar företaget licenserna kan du flytta bokföringen med SIE-filer i stället."
)

# The same refusal on a login that renews a connection. The callback cannot tell which scopes the login asked for, so it
# names none; nothing was exchanged, so the existing connection stands.
FORTNOX_SCOPE_LICENCE_RECONNECT_MESSAGE = (
  "Fortnox nekade inloggningen: Fortnox-företaget saknar licens för något som Fortknox bad om att få läsa. "
  + "Anslutningen du redan har påverkas inte. "
  + "Har du flera företag i Fortnox: försök igen och välj samma företag som förut. "
  + "Annars: kontrollera företagets licenser i Fortnox och försök igen."
)


async def _translate_oauth_error(session: AsyncSession, error: str, description: str | None, consent_id: str) -> str:
  """A provider's OAuth error as actionable Swedish guidance, else the raw provider message, so an unknown error is
  never hidden. `consent_id` comes from the state row, never from the query."""
  licence = fortnox_login_licence_refusal(error)
  if licence == "scope":
    return FORTNOX_SCOPE_LICENCE_RECONNECT_MESSAGE if await provider_client.consent_holds_tokens(session, consent_id) else FORTNOX_SCOPE_LICENCE_MESSAGE
  if licence == "app" or is_missing_license_error(f"{error} {description or ''}"):
    return (
      'Du behöver aktivera tilläggstjänsten "Fortnox Integration" (~149 kr/mån) på ditt Fortnox-konto innan du kan ansluta. '
      + "Aktivera den under Inställningar → Tilläggstjänster i Fortnox och försök igen."
    )
  if error == "access_denied":
    return OAUTH_CANCELLED_MESSAGE
  if error == "invalid_scope":
    return "Tredjepartsappen har inte rätt behörigheter för ditt konto. Kontakta supporten."
  return f"{error}: {description}" if description else error


def enabled_providers() -> list[MigrationProviderInfo]:
  """WINT ships dark until its connection is verified against a live account: WINT_MIGRATION_ENABLED=true launches it."""
  return [p for p in MIGRATION_PROVIDERS if p["id"] != "wint" or settings.WINT_MIGRATION_ENABLED == "true"]


def resolve_arcim_callback_url(provider: str) -> str:
  """The OAuth callback URL, for both legs of the flow: the redirect_uri of the authorization request and of the token
  exchange must be byte-identical (RFC 6749 4.1.3). The per-provider override lets a development environment route
  through one registered URI."""
  override = {"visma": settings.VISMA_REDIRECT_URI, "fortnox": settings.FORTNOX_REDIRECT_URI}.get(provider, "")
  return override if override.strip() else f"{settings.FRONTEND_BASE_URL}{CALLBACK_PATH}"


def request_origin(request: Request) -> str:
  """The web origin the request came from. Accounted served the page and the API on one host and read the Host header;
  here the web app calls the API cross-origin, so the browser's Origin header names the page's host. Without one (a
  plain navigation) it is the Host header, as in the TS. Never trusted by itself: see resolve_oauth_origin."""
  origin = request.headers.get("origin")
  if origin and urlsplit(origin).scheme in ("http", "https") and url_origin(origin) == origin:
    return origin
  own = url_origin(str(request.url)) or ""
  host = request.headers.get("host")
  if not host:
    return own
  candidate = f"{request.url.scheme}://{host}"
  parsed = url_origin(candidate)
  # `candidate.host !== host.toLowerCase()`: anything the URL parser reads as more than a host is refused.
  return parsed if parsed is not None and parsed == candidate.lower() else own


def _app_origin(request: Request) -> str:
  return url_origin(settings.FRONTEND_BASE_URL or str(request.url)) or ""


async def resolve_oauth_origin(request: Request, session: AsyncSession) -> str:
  """The origin the login window reports back to: the request's when it is the app's or a registered brand's, else the
  app's. Brand domains are HTTPS origins, so a hostname lookup never authorizes a port or a downgrade to HTTP."""
  origin = request_origin(request)
  app_origin = _app_origin(request)
  if origin == app_origin:
    return app_origin
  parts = urlsplit(origin)
  if parts.scheme != "https" or parts.port or not parts.hostname:
    return app_origin
  brand = await branding.resolve_brand_by_host(parts.netloc, session=session)
  return origin if brand and url_origin(f"https://{brand.domain}") == origin else app_origin


async def _build_oauth_url(
  session: AsyncSession, consent_id: str, provider: str, initiated_by_user_id: str, origin: str, *, document_scopes: bool | None = None
) -> str:
  """A provider authorization URL bound to an existing consent, for a first connect and a reconnect alike. The state is
  the one-time code of a server-written row and encodes nothing."""
  otc = await provider_client.generate_otc(session, consent_id, initiated_by_user_id, origin)
  return await provider_client.get_auth_url(provider, otc["code"], resolve_arcim_callback_url(provider), document_scopes=document_scopes)


async def _build_activation_url(session: AsyncSession, provider: str, consent_id: str, user_id: str, request: Request) -> dict[str, str]:
  """`{activationUrl}` for a Björn Lundén consent when BL has issued this install an activation key, else nothing. The
  same state row as the OAuth providers; the manual User-Key field stays next to the button."""
  activation_key = get_bjorn_lunden_activation_key() if provider == "bjornlunden" else None
  if not activation_key:
    return {}
  otc = await provider_client.generate_otc(session, consent_id, user_id, await resolve_oauth_origin(request, session))
  return {"activationUrl": build_lundify_activation_url(activation_key, resolve_arcim_callback_url("bjornlunden"), otc["code"])}


async def connect(request: Request, ctx: ExtensionContext) -> Response:
  """POST /connect: create (or reuse) a consent and answer how to authorize it."""
  body = await read_body(request)
  provider = body.get("provider")
  if not provider:
    return error_response_from_code("VALIDATION_ERROR", response_log, details={"field": "provider", "reason": "required"})
  info = next((p for p in enabled_providers() if p["id"] == provider), None)
  if info is None:
    return error_response_from_code("PROVIDER_INVALID", response_log, details={"provider": provider})
  try:
    return await _connect(request, ctx, body, info)
  except Exception as error:
    ctx.log.error("arcim connect failed", error, {"provider": provider})  # noqa: TRY400 (the TS log line)
    return error_response_from_code("PROVIDER_CONNECT_FAILED", response_log, details={"reason": str(error)})


async def _connect(request: Request, ctx: ExtensionContext, body: dict[str, Any], info: MigrationProviderInfo) -> Response:
  session, provider = ctx.session, info["id"]

  async def remember(consent_id: str) -> None:
    await ctx.settings.set("consent_id", consent_id)
    await ctx.settings.set("provider", provider)

  existing = [c for c in await provider_client.list_consents(session, ctx.company_id) if c["provider"] == provider]

  # Reconnect: the stored tokens are dead, so auth runs again against the SAME consent and overwrites them in place.
  if body.get("reconnect") and existing:
    stale = existing[0]
    await remember(stale["id"])
    if info["authType"] == "oauth":
      auth_url = await _build_oauth_url(
        session, stale["id"], provider, ctx.user_id, await resolve_oauth_origin(request, session), document_scopes=body.get("documentScopes") is True
      )
      return JSONResponse({"consentId": stale["id"], "authType": "oauth", "authUrl": auth_url, "reconnect": True})
    activation = await _build_activation_url(session, provider, stale["id"], ctx.user_id, request)
    return JSONResponse({"consentId": stale["id"], "authType": "token", "reconnect": True, **activation})

  # Already connected, or credentials submitted but the migration not completed: straight to the preview.
  reusable = next((c for c in existing if c["status"] == 1), None)
  pending = [c for c in existing if c["status"] == 0]
  if reusable is None:
    for consent in pending:
      if await provider_client.consent_holds_tokens(session, consent["id"]):
        reusable = consent
        break
  if reusable is not None:
    await remember(reusable["id"])
    return JSONResponse({"consentId": reusable["id"], "authType": info["authType"], "alreadyConnected": True})

  created = await provider_client.create_consent(
    session, ctx.company_id, provider, f"gnubok-migration-{ctx.user_id}", body.get("orgNumber"), body.get("companyName")
  )
  # The earlier token-less attempts are abandoned. A login still open in another window moves onto this attempt first:
  # deleting its consent takes its state with it.
  if pending:
    await provider_client.move_open_logins(session, [c["id"] for c in pending], created["id"])
    for consent in pending:
      await provider_client.delete_consent(session, consent["id"])
  await remember(created["id"])

  if info["authType"] == "oauth":
    auth_url = await _build_oauth_url(session, created["id"], provider, ctx.user_id, await resolve_oauth_origin(request, session))
    return JSONResponse({"consentId": created["id"], "authType": "oauth", "authUrl": auth_url})
  activation = await _build_activation_url(session, provider, created["id"], ctx.user_id, request)
  return JSONResponse({"consentId": created["id"], "authType": "token", **activation})


_TOKEN_VERDICT_CODES = {
  "company-not-found": "BOKIO_COMPANY_NOT_FOUND",
  "company-id-invalid": "BOKIO_COMPANY_ID_INVALID",
  "integration-not-activated": "BL_INTEGRATION_NOT_ACTIVATED",
  "company-key-not-found": "BL_COMPANY_KEY_NOT_FOUND",
  "plan-no-api": "BOKIO_PLAN_NO_API",
}


async def submit_token(request: Request, ctx: ExtensionContext) -> Response:
  """POST /submit-token: the credentials of a token-based provider. `companyId` in the body is the provider-side
  company (BL User-Key, Briox account id, Bokio company GUID), never the caller's tenant."""
  body = await read_body(request)
  consent_id, provider, api_token, provider_company_id = body.get("consentId"), body.get("provider"), body.get("apiToken"), body.get("companyId")
  if not consent_id or not provider:
    return error_response_from_code("VALIDATION_ERROR", response_log, details={"fields": ["consentId", "provider"], "reason": "required"})
  missing = missing_token_credential(provider, api_token, provider_company_id)
  if missing is not None:
    code = "PROVIDER_TOKEN_REQUIRED" if missing == "secret" else "PROVIDER_COMPANY_ID_REQUIRED"
    return error_response_from_code(code, response_log, details={"provider": provider})

  try:
    await provider_client.submit_provider_token(ctx.session, consent_id, provider, api_token or "client_credentials", provider_company_id, ctx.company_id)
    return JSONResponse({"success": True, "consentId": consent_id})
  except (ProviderTokenInvalidError, ProviderCompanyMismatchError, ConsentNotFoundError) as error:
    # A verdict on what was pasted is the user's to fix: a warning, not a server error.
    ctx.log.warn("arcim submit-token refused", {"provider": provider, "err": {"name": type(error).__name__, "message": str(error)}})
    if isinstance(error, ConsentNotFoundError):
      return error_response_from_code("PROVIDER_CONSENT_NOT_FOUND", response_log, details={"consentId": consent_id})
    if isinstance(error, ProviderTokenInvalidError):
      code = _TOKEN_VERDICT_CODES.get(error.kind, "PROVIDER_TOKEN_INVALID")
      return error_response_from_code(code, response_log, details={"provider": provider, "reason": str(error)})
    message_sv, message_en = company_mismatch_messages(error)
    return error_response_from_code(
      "PROVIDER_COMPANY_MISMATCH",
      response_log,
      message_sv=message_sv,
      message_en=message_en,
      details={
        "provider": provider,
        "expectedOrgNumber": error.expected_org_number,
        "actualOrgNumber": error.actual_org_number,
        "actualCompanyName": error.actual_company_name,
      },
    )
  except Exception as error:
    ctx.log.error("arcim submit-token failed", error, {"provider": provider})  # noqa: TRY400 (the TS log line)
    return error_response_from_code("PROVIDER_TOKEN_SUBMIT_FAILED", response_log, details={"reason": str(error)})


# ── OAuth callback ───────────────────────────────────────────────────────────────────────────────────────────────

# no-store and location.replace: the callback URL carries a one-time state a code has already spent, so a Back or a
# reload onto it can only fail.
_PAGE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _js_literal(value: Any) -> str:
  """JSON for embedding inside <script>: `<` escaped so the value cannot break out of the tag."""
  return js_stringify(value).replace("<", "\\u003c")


@dataclass(slots=True)
class _Outcome:
  """How the callback answers: the popup page, or the same outcome as JSON for the web app's page."""

  request: Request
  response_origin: str

  @property
  def json_hop(self) -> bool:
    """The web page's call asks for JSON; a provider's redirect (a navigation) never does."""
    return "application/json" in self.request.headers.get("accept", "").lower()

  def _answer(self, *, title: str, note: str, message: str | None, post: dict[str, Any], fallback_url: str, close: bool) -> Response:
    if self.json_hop:
      outcome = {
        "title": title,
        "note": note,
        "message": message,
        "post": post,
        "targetOrigin": self.response_origin,
        "fallbackUrl": fallback_url,
        "close": close,
      }
      return JSONResponse({"outcome": outcome}, headers=_PAGE_HEADERS)
    closing = "\n              window.close();" if close else ""
    html = render_popup_outcome_page(
      PopupOutcomePage(
        title=title,
        message=message,
        note=note,
        csp_nonce=request_csp_nonce(self.request.headers),
        script=f"""
            if (window.opener) {{
              window.opener.postMessage({_js_literal(post)}, {_js_literal(self.response_origin)});{closing}
            }} else {{
              window.location.replace({_js_literal(fallback_url)});
            }}
          """,
      )
    )
    return Response(html, headers={"Content-Type": "text/html; charset=utf-8", **_PAGE_HEADERS})

  def error(self, reason: str, consent_id: str | None = None, url_reason: str | None = None) -> Response:
    """The failed outcome. The popup stays open: the message is dropped whenever its origin differs from the opener's,
    and closing anyway turns such drift into an invisible failure. `url_reason` is what the no-opener fallback carries
    when `reason` names something that must not land in a URL (history, request logs, analytics)."""
    cancelled = reason == OAUTH_CANCELLED_MESSAGE
    query = [("migration", "error"), ("reason", url_reason if url_reason is not None else reason)]
    if consent_id:
      query.append(("consentId", consent_id))
    if cancelled:
      query.append(("cancelled", "1"))
    return self._answer(
      title="Anslutningen misslyckades",
      message=reason,
      note="Du kan stänga det här fönstret.",
      post={"type": "arcim-oauth-error", "reason": reason, "cancelled": cancelled},
      fallback_url=f"{self.response_origin}/import?{'&'.join(f'{k}={_form_encode(v)}' for k, v in query)}",
      close=False,
    )

  def success(self, consent_id: str) -> Response:
    return self._answer(
      title="Anslutningen lyckades",
      message=None,
      note="Du kan stänga det här fönstret.",
      post={"type": "arcim-oauth-success", "consentId": consent_id},
      fallback_url=f"{self.response_origin}/import?migration=connected&consentId={consent_id}",
      close=True,
    )

  def redirect(self, url: str) -> Response:
    if self.json_hop:
      return JSONResponse({"redirect": url}, headers=_PAGE_HEADERS)
    return RedirectResponse(url, status_code=302, headers=_PAGE_HEADERS)


async def _session_user_id(request: Request, session: AsyncSession) -> str | None:
  """The signed-in user of the completing browser, from the bearer the web page sends."""
  info = await route_context.request_user(request)
  if info is None:
    return None
  return str((await user_service.get_or_create_by_sub(session, info.sub, info.email)).id)


async def callback(request: Request, _ctx: ExtensionContext | None) -> Response:
  """GET /callback (skip_auth): the provider's answer to a login. Everything it acts on comes from a server-written
  provider_otc row it consumes atomically; nothing from the query but the opaque token is trusted."""
  query = request.query_params
  code, handoff, state = query.get("code"), query.get("handoff"), query.get("state")
  # Lundify's activation redirect comes back as `?publicKey={User-Key}&extra={our state}`: folded into the OAuth shape
  # so the state consumption, initiator binding and handoff below run unchanged.
  if not code and not handoff and query.get("publicKey") and query.get("extra"):
    code, state = query["publicKey"], query["extra"]
  oauth_error, oauth_description = query.get("error"), query.get("error_description")
  outcome = _Outcome(request, _app_origin(request))

  if not handoff and oauth_error:
    facts = {"error": oauth_error, "errorDescription": oauth_description, "hasCode": bool(code), "hasState": bool(state)}
    if oauth_error == "access_denied":
      module_log.warn("OAuth callback cancelled by the user at the provider", facts)
    else:
      module_log.error("OAuth callback returned provider error", facts)

  if not handoff and ((not code and not oauth_error) or not state):
    module_log.error("OAuth callback missing code or state", {"hasCode": bool(code), "hasState": bool(state), "queryKeys": list(query.keys())})
    return outcome.error("Återanropet saknade code eller state. Försök igen.")

  session: AsyncSession = request.state.async_session
  known_consent: list[str] = []
  try:
    return await _finish_callback(request, session, outcome, known_consent, code, handoff, state or "", oauth_error, oauth_description)
  except ProviderCompanyMismatchError as error:
    # Tokens for the WRONG company: nothing was stored. The session was checked against the initiator, so the name goes
    # only to the user who signed in to that company; the fallback URL gets the registry sentence, because an enskild
    # firma's org number is a personnummer.
    module_log.warn("OAuth callback exchange refused", {"errorName": type(error).__name__})
    entry = get_error_entry("PROVIDER_COMPANY_MISMATCH")
    return outcome.error(company_mismatch_messages(error)[0], known_consent[0] if known_consent else None, entry.message_sv if entry else None)
  except ProviderTokenInvalidError as error:
    module_log.warn("OAuth callback exchange refused", {"errorName": type(error).__name__})
    code_by_kind = {"integration-not-activated": "BL_INTEGRATION_NOT_ACTIVATED", "company-key-not-found": "BL_COMPANY_KEY_NOT_FOUND"}
    entry = get_error_entry(code_by_kind.get(error.kind, "PROVIDER_TOKEN_INVALID"))
    return outcome.error(entry.message_sv if entry else str(error), known_consent[0] if known_consent else None)
  except Exception as error:
    module_log.error("OAuth callback exchange failed", error)
    return outcome.error(str(error), known_consent[0] if known_consent else None)


async def _finish_callback(
  request: Request,
  session: AsyncSession,
  outcome: _Outcome,
  known_consent: list[str],
  code: str | None,
  handoff: str | None,
  state: str,
  oauth_error: str | None,
  oauth_description: str | None,
) -> Response:
  """`known_consent` receives the consent id once the completing session is known to be the initiator's: a refused
  completion must not hand it to whoever is refused."""
  current_origin = request_origin(request)
  # A provider error without a code (a cancel) only reads the row: nothing is exchanged, so the state stays unspent.
  resolved_handoff = await provider_client.consume_handoff(session, handoff, current_origin) if handoff else None
  resolved: provider_client.ResolvedOAuthState | None
  if handoff:
    resolved = resolved_handoff
  elif oauth_error and not code:
    resolved = await provider_client.peek_oauth_state(session, state)
  else:
    resolved = await provider_client.consume_oauth_state(session, state)
  # The state is spent whatever happens next, and its row lock is not held through the provider's exchange.
  await session.commit()

  if resolved is None:
    module_log.error(
      "OAuth callback state rejected",
      {"hasCode": bool(code), "stateLength": len(handoff or state), "reason": await provider_client.oauth_state_rejection_reason(session, handoff or state)},
    )
    return outcome.error(STATE_REJECTED_MESSAGE)

  consent_id, provider, initiator_id = resolved["consentId"], resolved["provider"], resolved["userId"]
  outcome.response_origin = resolved["origin"] or outcome.response_origin
  if resolved_handoff is not None:
    provider_error, code = resolved_handoff["providerError"], resolved_handoff["providerCode"]
  else:
    provider_error = await _translate_oauth_error(session, oauth_error, oauth_description, consent_id) if oauth_error else None

  # The state proves the callback belongs to a flow WE started, not who is finishing it. Unless the completing browser's
  # session is the initiator's, a victim lured into approving someone else's consent would have their ledger imported
  # into a stranger's company.
  if not initiator_id:
    module_log.error("OAuth callback state carries no initiator; refusing", {"consentId": consent_id})
    return outcome.error(STATE_REJECTED_MESSAGE)

  # Hop 1 has no brand-domain session. Only the server-written origin chooses the destination, and the provider's
  # credentials never enter its URL.
  if not handoff and resolved["origin"] and outcome.response_origin != current_origin:
    result = {"provider_error": provider_error} if provider_error is not None else {"provider_code": code}
    following = await provider_client.mint_handoff(session, consent_id, initiator_id, outcome.response_origin, **result)
    return outcome.redirect(f"{outcome.response_origin}{CALLBACK_PATH}?handoff={_form_encode(following['code'])}")

  initiator = await oauth_flow_binding.require_flow_initiator(
    request, initiator_id, read_session_user_id=lambda: _session_user_id(request, session), flow="arcim-migration.callback"
  )
  if not initiator.ok:
    module_log.error("OAuth callback refused: completing session is not the initiator", {"consentId": consent_id, "reason": initiator.reason})
    return outcome.error(SESSION_MISSING_MESSAGE if initiator.reason == "no_session" else oauth_flow_binding.FLOW_INITIATOR_MISMATCH_MESSAGE)

  known_consent.append(consent_id)
  if provider_error is not None:
    return outcome.error(provider_error, consent_id)
  if not code:
    return outcome.error(STATE_REJECTED_MESSAGE)

  if provider == "bjornlunden":
    # Lundify handed back the company's User-Key: the same probe-then-store path as the manual field, owned by the
    # consent's own company.
    await provider_client.submit_provider_token(session, consent_id, provider, "client_credentials", code, resolved["companyId"])
  else:
    await provider_client.exchange_auth_token(session, consent_id, provider, code, resolve_arcim_callback_url(provider))
  return outcome.success(consent_id)


# ── Accept and disconnect ────────────────────────────────────────────────────────────────────────────────────────


async def _own_consent(ctx: ExtensionContext, consent_id: Any) -> bool:
  """Whether the consent belongs to the caller's company, checked before it is changed."""
  found = await attempt(
    ctx.session,
    "SELECT 1 AS one FROM provider_consents WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(consent_id), "c": ctx.company_id},
  )
  return found.first is not None


async def accept(request: Request, ctx: ExtensionContext) -> Response:
  """POST /accept: mark the consent accepted after a completed migration."""
  consent_id = (await read_body(request)).get("consentId")
  if not consent_id:
    return JSONResponse({"error": "consentId is required"}, status_code=400)
  if not await _own_consent(ctx, consent_id):
    return error_response_from_code("PROVIDER_CONSENT_NOT_FOUND", response_log, details=UNDEFINED)
  try:
    await provider_client.accept_consent(ctx.session, consent_id)
    return JSONResponse({"success": True})
  except Exception as error:
    module_log.error("arcim accept failed", error, {"consentId": consent_id})
    return error_response_from_code("PROVIDER_ACCEPT_FAILED", response_log, details={"reason": str(error)})


async def disconnect(request: Request, ctx: ExtensionContext) -> Response:
  """DELETE /disconnect: revoke the consent and forget its tokens."""
  consent_id = (await read_body(request)).get("consentId")
  if not consent_id:
    return JSONResponse({"error": "consentId is required"}, status_code=400)
  if not await _own_consent(ctx, consent_id):
    return error_response_from_code("PROVIDER_CONSENT_NOT_FOUND", response_log, details=UNDEFINED)
  try:
    await provider_client.delete_consent(ctx.session, consent_id)
    await ctx.settings.clear("consent_id")
    await ctx.settings.clear("provider")
    return JSONResponse({"success": True})
  except Exception as error:
    ctx.log.error("arcim disconnect failed", error, {"consentId": consent_id})  # noqa: TRY400 (the TS log line)
    return error_response_from_code("PROVIDER_DISCONNECT_FAILED", response_log, details={"reason": str(error)})
