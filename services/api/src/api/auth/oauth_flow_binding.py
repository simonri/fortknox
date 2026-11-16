"""Bind the completion of a browser-driven OAuth/consent flow to the user who started it (port of
src/lib/auth/oauth-flow-binding.ts, ported early by auth.api.01 from auth.api.02).

The integration OAuth callbacks (Enable Banking, Stripe Connect, WooCommerce wc-auth) locate the pending connection
row by the single-use state token and finalize it for that row's user and company. The token proves the callback
belongs to a flow we started; it does not prove that the browser completing it belongs to the user who started it.
This helper compares the signed-in user with the expected initiator:

- ok: the session user is the initiator.
- no_session: nobody is signed in; the response redirects (307) to /login?next=<this callback> on the recorded
  initiating origin when it is trusted, else the callback's own host when trusted, else the request origin.
- mismatch: a different user is signed in; a 403 in the canonical error envelope.

Deliberately not require_auth: an equality check on identity, not an authorization gate (the start route already
ran the MFA-enforcing guard), and a 403 here for an AAL1 session would strand the user.

Fortknox: Accounted read the session from the request's cookies. The API authenticates with the Auth0 bearer token,
so the caller passes `read_session_user_id`, which answers the signed-in user's id for this request (or None, or
raises); a failure is "no session" (fail closed), as a thrown client was.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode

import structlog
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.common.whatwg_url import url_origin
from api.companies import service as companies_service

log = structlog.get_logger("auth/oauth-flow-binding")

FLOW_INITIATOR_MISMATCH_MESSAGE = (
  "Anslutningen kunde inte slutföras: den startades från ett annat användarkonto än det du är inloggad med. "
  + "Logga in med det kontot eller starta anslutningen på nytt."
)
FLOW_INITIATOR_MISMATCH_MESSAGE_EN = (
  "The connection could not be completed: it was started from a different user account than the one you are signed "
  + "in with. Sign in with that account or start the connection again."
)


@dataclass(frozen=True, slots=True)
class FlowInitiatorResult:
  ok: bool
  user_id: str | None = None
  reason: Literal["no_session", "mismatch"] | None = None
  response: Response | None = None
  session_user_id: str | None = None


def redact_user_id(user_id: str | None) -> str:
  """A stable prefix of a user id for log lines: enough to correlate, not enough to identify."""
  if not user_id:
    return "(none)"
  return user_id if len(user_id) <= 8 else f"{user_id[:8]}..."


def _path_and_query(request: Request) -> str:
  query = request.url.query
  return f"{request.url.path}?{query}" if query else request.url.path


async def build_login_redirect(request: Request, return_origin: str | None = None) -> Response:
  """The /login redirect for a callback reached without a session; `next` is the callback's own path and query, so
  signing in resumes the flow. A login bounce carries no token, so a failed brands lookup degrades to the canonical
  host."""
  from api.settings import settings

  if return_origin:
    app_origin = await companies_service.resolve_trusted_app_origin(return_origin, on_lookup_failure="canonical")
  elif settings.FRONTEND_BASE_URL:
    app_origin = await companies_service.resolve_request_app_origin(request.headers, str(request.url), on_lookup_failure="canonical")
  else:
    app_origin = url_origin(str(request.url)) or ""
  login = f"{app_origin}/login?{urlencode({'next': _path_and_query(request)})}"
  return RedirectResponse(login, status_code=307)


async def require_flow_initiator(
  request: Request,
  expected_user_id: str,
  *,
  read_session_user_id: Callable[[], Awaitable[str | None]],
  flow: str = "oauth-callback",
  return_origin: str | None = None,
) -> FlowInitiatorResult:
  path = request.url.path

  session_user_id: str | None = None
  try:
    found = await read_session_user_id()
    if found:
      session_user_id = str(found)
  except Exception as e:
    log.error("could not read the session for an OAuth callback", flow=flow, path=path, error=repr(e))  # noqa: TRY400 - the TS log.error

  if not session_user_id:
    log.warning("oauth callback reached without a session; sending to login", flow=flow, path=path, expectedUser=redact_user_id(expected_user_id))
    return FlowInitiatorResult(ok=False, reason="no_session", response=await build_login_redirect(request, return_origin))

  if session_user_id != expected_user_id:
    log.warning(
      "oauth callback completed by a different user than the initiator",
      flow=flow,
      path=path,
      expectedUser=redact_user_id(expected_user_id),
      sessionUser=redact_user_id(session_user_id),
      alert=True,
    )
    response = JSONResponse(
      {
        "error": {
          "code": "OAUTH_FLOW_INITIATOR_MISMATCH",
          "message": FLOW_INITIATOR_MISMATCH_MESSAGE,
          "message_en": FLOW_INITIATOR_MISMATCH_MESSAGE_EN,
        }
      },
      status_code=403,
    )
    return FlowInitiatorResult(ok=False, reason="mismatch", response=response, session_user_id=session_user_id)

  return FlowInitiatorResult(ok=True, user_id=session_user_id)
