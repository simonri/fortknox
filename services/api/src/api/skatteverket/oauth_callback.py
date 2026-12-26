"""GET /callback: Skatteverket sends the browser back after the BankID login (src/extensions/general/skatteverket/index.ts).

Unauthenticated by nature. The flow is the oauth_flows row the state names, and before its one-shot row is spent the completing
browser is bound to the user who started it and that user's membership is checked: the tokens are stored for that user, so a victim
lured into approving someone else's consent never has their BankID access stored under them, and nobody burns a live flow by
reaching its URL signed out.

On the registered callback host, which may not be the host the flow started on, no session can exist: hop 1 stashes the provider's
result under a handoff id and sends the browser to the flow's own origin, where hop 2 finishes it.

Every refusal of a state or handoff reads the same (an oracle otherwise); the log names the check, never the value or the user."""

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.auth import oauth_flow_binding
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.auth.oauth_flows import (
  OAuthFlow,
  OAuthFlowIdentity,
  UsedOAuthFlow,
  consume_oauth_flow_handoff,
  consume_oauth_flow_state,
  inspect_oauth_flow_handoff,
  inspect_oauth_flow_state,
  mint_oauth_flow_handoff,
  peek_oauth_flow_handoff,
  peek_oauth_flow_state,
  request_matches_origin,
  resolve_oauth_origin,
)
from api.common import route_context
from api.common.db.context import DBContext, set_session_context
from api.common.error_messages import user_facing_failure
from api.common.fetch_with_timeout import SKATTEVERKET_EXCHANGE_TIMEOUT_MS, is_timeout_error
from api.common.logger import create_logger
from api.common.security.csp import request_csp_nonce
from api.common.whatwg_url import url_origin
from api.companies.standalone_page import PopupOutcomePage, render_popup_outcome_page
from api.mcp import service as connect
from api.settings import settings
from api.skatteverket.connect_routes import CALLBACK_PATH
from api.skatteverket.oauth import exchange_code_for_tokens
from api.skatteverket.oauth_hop import browser_request, for_caller, outcome_json, private_redirect, redirect, set_query_params, wants_json
from api.skatteverket.route_support import query_param
from api.skatteverket.token_store import get_tokens, keep_written, store_tokens
from api.users.service import user_service
from api.worker import enqueue_job

log = create_logger("skatteverket")

STATE_REJECTED = "Anslutningen kunde inte verifieras (ogiltig eller förbrukad state). Stäng fliken och försök ansluta igen."
SESSION_MISSING = "Sessionen har gått ut. Stäng fliken, logga in och försök ansluta igen."
CONNECT_FAILED = "Ett tekniskt fel uppstod när anslutningen till Skatteverket skulle slutföras. Försök ansluta igen med BankID."
EXCHANGE_TIMED_OUT = "Tidsgränsen mot Skatteverket överskreds: försök igen med BankID"
CONSENT_DENIED = "Inloggningen hos Skatteverket avbröts eller godkändes inte. Anslut igen och slutför med BankID."
CONSENT_UNAVAILABLE = "Skatteverkets inloggning svarar inte just nu. Försök ansluta igen om en stund."
CONSENT_FAILED = "Skatteverket kunde inte slutföra inloggningen. Försök ansluta igen."
_CONSENT_MESSAGES = frozenset({CONSENT_DENIED, CONSENT_UNAVAILABLE, CONSENT_FAILED})
"""The only text a handoff may put on the page."""

REPLAY_WAIT_AFTER_USE_MS = SKATTEVERKET_EXCHANGE_TIMEOUT_MS + 7_000
"""How long after the first delivery spent the state a second one waits for it to store the connection: the exchange's own timeout
plus the hops around it. A phone that opens the redirect in two tabs sends both within seconds."""
REPLAY_POLL_MS = 500


def _consent_message(code: str) -> str:
  """What the page says for an OAuth error (RFC 6749 4.1.2.1); Skatteverket's own description goes to the log."""
  if code == "access_denied":
    return CONSENT_DENIED
  return CONSENT_UNAVAILABLE if code in ("server_error", "temporarily_unavailable") else CONSENT_FAILED


def _js_literal(value: str) -> str:
  """A JSON string that cannot close the script element."""
  return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")


def _encode(value: str) -> str:
  return quote(value, safe="!*'()")


def _default_error_path(message: str) -> str:
  return f"/reports?tab=vat-declaration&skv_error={_encode(message)}"


def _with(return_to: str, parameter: str) -> str:
  return f"{return_to}{'&' if '?' in return_to else '?'}{parameter}"


def _success_path(return_to: str | None) -> str:
  return _with(return_to or "/reports?tab=vat-declaration", "skv_connected=true")


def _error_path(return_to: str | None, message: str) -> str:
  return _with(return_to, f"skv_error={_encode(message)}") if return_to else _default_error_path(message)


async def _is_company_member(session: AsyncSession, company_id: str, user_id: str) -> bool:
  """The token write below is ours alone to guard, and a membership can be revoked between /authorize and here (#1091)."""
  result = await session.execute(text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  return result.first() is not None


@dataclass(frozen=True, slots=True)
class _Claimed:
  """A consumed flow with what the provider answered. `user_id` is the bound initiator, None on hop 1."""

  flow: OAuthFlow
  code: str | None
  provider_error: str | None
  user_id: str | None


class _Callback:
  def __init__(self, request: Request, session: AsyncSession) -> None:
    self.caller = request
    self.request = browser_request(request)
    self.session = session
    # Where the opener tab lives: the app's origin until the flow row says otherwise, never the request's word.
    self.origin = url_origin(settings.FRONTEND_BASE_URL or "http://localhost:3000") or ""

  # ── The pages ─────────────────────────────────────────────────────────────────────────────────────────────────

  def _page(self, title: str, message: str | None, post: str, fallback_path: str, *, close: bool) -> Response:
    """Tells the opener and, without one, replaces this URL (whose code is spent) so Back cannot re-run it."""
    nonce = request_csp_nonce(self.request.headers)
    script = f"""
      if (window.opener) {{
        window.opener.postMessage({post}, {_js_literal(self.origin)});
        {"window.close();" if close else ""}
      }} else {{
        window.location.replace({_js_literal(self.origin + fallback_path)});
      }}
    """
    html = render_popup_outcome_page(PopupOutcomePage(title=title, message=message, note="Du kan stänga det här fönstret.", script=script, csp_nonce=nonce))
    headers = {
      "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; base-uri 'none'; form-action 'none'",
      "Cache-Control": "no-store",
      "Referrer-Policy": "no-referrer",
    }
    return Response(html, media_type="text/html; charset=utf-8", headers=headers)

  def succeed(self, path: str) -> Response:
    if wants_json(self.caller):
      return outcome_json({"outcome": "success", "origin": self.origin, "fallback": path, "close": True})
    return self._page("Anslutningen lyckades", None, "{ type: 'skatteverket-oauth-success' }", path, close=True)

  def fail(self, reason: str, path: str | None = None, *, close: bool = False) -> Response:
    """The tab stays open with the reason. `close` is for a flow whose own origin is unknown: its opener may never hear the
    message, and the panels' closed-tab watcher is then what resets them."""
    path = path or _default_error_path(reason)
    if wants_json(self.caller):
      return outcome_json({"outcome": "error", "reason": reason, "origin": self.origin, "fallback": path, "close": close})
    return self._page("Anslutningen misslyckades", reason, f"{{ type: 'skatteverket-oauth-error', reason: {_js_literal(reason)} }}", path, close=close)

  def refuse(self, check: str, **detail: str) -> Response:
    log.warn("skatteverket callback refused the flow", {"check": check, **detail})
    return self.fail(STATE_REJECTED, close=True)

  # ── Who is here ───────────────────────────────────────────────────────────────────────────────────────────────

  async def _session_user_id(self) -> str | None:
    info = await route_context.request_user(self.request)
    return str((await user_service.get_or_create_by_sub(self.session, info.sub, info.email)).id) if info else None

  async def _bind_initiator(self, identity: OAuthFlowIdentity) -> str | Response:
    self.origin = identity.origin
    initiator = await oauth_flow_binding.require_flow_initiator(
      self.request, identity.user_id, read_session_user_id=self._session_user_id, flow="skatteverket.callback", return_origin=identity.origin
    )
    if not initiator.ok or not initiator.user_id:
      if initiator.reason == "no_session" and initiator.response:
        return initiator.response
      return self.fail(FLOW_INITIATOR_MISMATCH_MESSAGE)
    if not await _is_company_member(self.session, identity.company_id, initiator.user_id):
      return self.fail("Behörighet saknas för företaget")
    return initiator.user_id

  # ── A second delivery of a spent state ────────────────────────────────────────────────────────────────────────

  async def _connection_stored_by(self, spent: UsedOAuthFlow) -> bool:
    """Whether the flow's tokens are stored, waiting for a first delivery that is still exchanging."""
    wait_until = spent.used_at + REPLAY_WAIT_AFTER_USE_MS
    while True:
      try:
        tokens = await get_tokens(self.session, spent.user_id, spent.company_id)
      except Exception as err:
        log.warn("stored connection unreadable for a second callback delivery", {"error": str(err)})
        return False
      if tokens and tokens.stored_at >= spent.started_at:
        return True
      if time.time() * 1000 + REPLAY_POLL_MS > wait_until:
        return False
      await asyncio.sleep(REPLAY_POLL_MS / 1000)

  async def _answer_replay(self, spent: UsedOAuthFlow) -> Response:
    """Lands where the first delivery landed, only for the signed-in initiator, still a member, once the connection exists. It
    consumes, exchanges and stores nothing, and a signed-out arrival is refused rather than sent to login."""
    initiator = await oauth_flow_binding.require_flow_initiator(
      self.request, spent.user_id, read_session_user_id=self._session_user_id, flow="skatteverket.callback.replay", return_origin=spent.origin
    )
    if not initiator.ok or not initiator.user_id:
      return self.refuse("used", replay="signed_out" if initiator.reason == "no_session" else "other_user")
    if not await _is_company_member(self.session, spent.company_id, initiator.user_id):
      return self.refuse("used", replay="not_member")
    if not await self._connection_stored_by(spent):
      return self.refuse("used", replay="not_connected")
    self.origin = spent.origin
    log.info("skatteverket callback answered a second delivery of a connected flow", {"companyId": spent.company_id})
    return self.succeed(_success_path(spent.return_to))

  async def _refuse_or_replay(self, state: str) -> Response:
    """Off the flow's own origin no session can be, so the browser goes there with the spent state, never the code."""
    inspected = await inspect_oauth_flow_state(self.session, state, "skatteverket")
    if inspected.status != "used" or inspected.flow is None:
      return self.refuse("lookup_failed" if inspected.status == "live" else inspected.status)
    if request_matches_origin(self.request, inspected.flow.origin):
      return await self._answer_replay(inspected.flow)
    return private_redirect(f"{inspected.flow.origin}{CALLBACK_PATH}?{urlencode({'replay': inspected.flow.id})}")

  async def _bounced_replay(self, state: str) -> Response:
    inspected = await inspect_oauth_flow_state(self.session, state, "skatteverket")
    if inspected.status != "used" or inspected.flow is None:
      return self.refuse(inspected.status, replay="bounced")
    if inspected.flow.origin != await resolve_oauth_origin(self.request):
      return self.refuse("used", replay="wrong_origin")
    return await self._answer_replay(inspected.flow)

  # ── Claiming the flow ─────────────────────────────────────────────────────────────────────────────────────────

  async def _claim_handoff(self, handoff_id: str) -> _Claimed | Response:
    arrived_on = await resolve_oauth_origin(self.request)
    identity = await peek_oauth_flow_handoff(self.session, handoff_id, arrived_on, "skatteverket")
    if identity is None:
      return self.refuse(await inspect_oauth_flow_handoff(self.session, handoff_id, arrived_on, "skatteverket"))
    bound = await self._bind_initiator(identity)
    if isinstance(bound, Response):
      return bound
    handoff = await consume_oauth_flow_handoff(self.session, handoff_id, arrived_on, "skatteverket")
    if handoff is None:
      return self.refuse(await inspect_oauth_flow_handoff(self.session, handoff_id, arrived_on, "skatteverket"))
    await keep_written(self.session)
    return _Claimed(handoff, handoff.provider_code, handoff.provider_error, bound)

  async def _claim_state(self, state: str, code: str | None, error: str | None) -> _Claimed | Response:
    identity = await peek_oauth_flow_state(self.session, state, "skatteverket")
    if identity is None:
      return await self._refuse_or_replay(state)
    bound: str | None = None
    if request_matches_origin(self.request, identity.origin):
      answer = await self._bind_initiator(identity)
      if isinstance(answer, Response):
        return answer
      bound = answer
    flow = await consume_oauth_flow_state(self.session, state, "skatteverket")
    if flow is None:
      # Lost to a concurrent delivery of the same redirect, or expired since the peek.
      return await self._refuse_or_replay(state)
    # Spent whatever happens next: the provider's code is one-shot too.
    await keep_written(self.session)
    if not error:
      return _Claimed(flow, code, None, bound)
    description = query_param(self.request, "error_description")
    log.warn(
      "skatteverket login returned an error",
      {"companyId": flow.company_id, "error": error[:100], "errorDescription": description[:500] if description else None},
    )
    return _Claimed(flow, code, _consent_message(error), bound)

  async def _hand_off(self, claimed: _Claimed) -> Response:
    """Hop 1: the provider's result waits, encrypted, under a separate id; no credential enters the URL."""
    flow, failed = claimed.flow, claimed.provider_error is not None
    try:
      result: dict[str, Any] = {"provider_error": claimed.provider_error} if failed else {"provider_code": claimed.code}
      handoff = await mint_oauth_flow_handoff(self.session, flow, **result)
      await keep_written(self.session)
    except Exception as err:
      log.error("oauth handoff mint failed", err, {"companyId": flow.company_id})  # noqa: TRY400 - create_logger's error
      return self.fail("Ett tekniskt fel uppstod. Försök igen.", _error_path(flow.return_to, "Ett tekniskt fel uppstod"))
    return private_redirect(f"{flow.origin}{CALLBACK_PATH}?{urlencode({'handoff': handoff})}")

  # ── The callback ──────────────────────────────────────────────────────────────────────────────────────────────

  def _to_connector_instance(self, state: str, code: str | None, error: str | None) -> Response:
    """A self-hosted instance started this consent through the broker, which registered our redirect_uri: send its browser home
    with the code and its own state. Nothing is exchanged here."""
    verified = connect.verify_connector_state(state)
    if not verified.get("ok") or verified["payload"].get("svc") != "skv":
      reason = "wrong_service" if verified.get("ok") else str(verified.get("reason"))
      return redirect(f"{settings.FRONTEND_BASE_URL}/?connector_error={_encode(reason)}")
    payload = verified["payload"]
    parameters = {
      "error": error,
      "error_description": query_param(self.request, "error_description"),
      "code": code,
      "state": payload.get("st"),
      "connector_state": state,
    }
    return redirect(set_query_params(payload["ret"], {key: value for key, value in parameters.items() if value}))

  async def answer(self) -> Response:
    code, state, error, handoff_id, replay = (query_param(self.request, name) for name in ("code", "state", "error", "handoff", "replay"))
    if not handoff_id and state and connect.is_connector_state(state):
      return self._to_connector_instance(state, code, error)
    if handoff_id:
      claimed = await self._claim_handoff(handoff_id)
    elif replay:
      return await self._bounced_replay(replay)
    elif state and (code or error):
      claimed = await self._claim_state(state, code, error)
    else:
      return self.fail("Saknar auktoriseringskod", close=True)
    if isinstance(claimed, Response):
      return claimed
    self.origin = claimed.flow.origin
    if not handoff_id and not request_matches_origin(self.request, claimed.flow.origin):
      return await self._hand_off(claimed)
    return await self._connect(claimed)

  async def _connect(self, claimed: _Claimed) -> Response:
    flow, user_id = claimed.flow, claimed.user_id
    about = {"companyId": flow.company_id}

    def fail(reason: str) -> Response:
      return self.fail(reason, _error_path(flow.return_to, reason))

    # The row was read twice: the session that passed the identity check is the one that must own the tokens.
    if not user_id or user_id != flow.user_id:
      log.error("oauth callback bound user diverged from the consumed flow", about)
      return fail(SESSION_MISSING)
    if claimed.provider_error is not None:
      return fail(claimed.provider_error if claimed.provider_error in _CONSENT_MESSAGES else CONSENT_FAILED)
    if not claimed.code:
      return fail(STATE_REJECTED)
    try:
      # The exchange repeats the redirect_uri Skatteverket saw and the verifier /authorize made.
      tokens = await exchange_code_for_tokens(claimed.code, flow.redirect_uri, flow.code_verifier, flow.connector_state)
      await store_tokens(self.session, user_id, tokens, flow.company_id)
    except Exception as err:
      log.error("token exchange failed", err, {**about, "userId": user_id})  # noqa: TRY400 - create_logger's error
      # A code lives five minutes: a timeout says so. A thrown text not written for the person stays in the log (crm#1944).
      return fail(EXCHANGE_TIMED_OUT if is_timeout_error(err) else user_facing_failure(err, CONNECT_FAILED))
    # The sync takes tens of seconds, so it runs after the answer: Next's `after()` is an actor here.
    enqueue_job("skatteverket.post_connect_refresh", user_id, flow.company_id)
    return self.succeed(_success_path(flow.return_to))


async def oauth_callback(request: Request, _ctx: Any = None) -> Response:
  session: AsyncSession = request.state.async_session
  await set_session_context(session, DBContext(actor_type="system", actor_label="skatteverket-oauth-callback"))
  return for_caller(request, await _Callback(request, session).answer())
