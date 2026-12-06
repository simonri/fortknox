"""What the gate answers when a request carries a session it could not check (port of src/lib/auth/auth-unavailable.ts).

Accounted's proxy answered this when Supabase Auth rate limited the refresh, answered 5xx or was not reachable. That
is not "signed out": the session is still valid at the auth service, so the cookies stay and the answer is "try
again", with a page that reloads by itself. Fortknox's counterpart of that outage is the Auth0 JWKS that cannot be
fetched (api.auth.dependencies.JWKSClient), already a 503 rather than a sign-out; the bodies here are Accounted's
(FOLLOWUPS: the JWKS 503 answers with them).
"""

import math
from typing import Literal

from fastapi.responses import HTMLResponse, JSONResponse

# The wait named on the response when the auth service gave none.
DEFAULT_RETRY_SECONDS = 10
MIN_RETRY_SECONDS = 5
MAX_RETRY_SECONDS = 60

AUTH_UNAVAILABLE_CODE = "AUTH_UNAVAILABLE"

MESSAGE_SV = "Vi kunde inte kontrollera din inloggning just nu. Du är fortfarande inloggad. Försök igen om en stund."
MESSAGE_EN = "We could not check your sign-in right now. You are still signed in. Try again in a moment."


def _retry_seconds(retry_after_seconds: float | None) -> int:
  wanted = DEFAULT_RETRY_SECONDS if retry_after_seconds is None else retry_after_seconds
  return min(MAX_RETRY_SECONDS, max(MIN_RETRY_SECONDS, math.ceil(wanted)))


# API routes that have to answer without a checked session: signing in (password, one-time code, BankID), signing up,
# asking for a reset and signing out. Everything else under /api answers the 503 below instead of a 401, because the
# browser reads a 401 as "no session" and sends the user to /login.
SESSIONLESS_AUTH_ROUTES = frozenset(
  {
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/otp",
    "/api/auth/sso",
    "/api/auth/oauth",
    "/api/auth/anonymous",
    "/api/auth/signup",
    "/api/auth/password-reset",
  }
)

# BankID sign-in and sign-up (start, collect, complete, cancel) run before a session exists.
BANKID_SIGN_IN_PREFIX = "/api/extensions/ext/tic/bankid/"

# APIs behind the public token pages (attest, sign, pay, connect a bank, payslip, verify a signed copy): the token in
# the request is the credential, and a visitor's own stale session has no say in them.
TOKEN_API_PREFIXES = ("/api/attest/", "/api/signera/", "/api/betala/", "/api/koppla/", "/api/payslip/", "/api/verifiera")


def api_path_answers_without_session(pathname: str) -> bool:
  """`pathname` is Accounted's (`/api` included; api.auth.mfa_gate.accounted_internal_path spells a Fortknox path)."""
  return pathname in SESSIONLESS_AUTH_ROUTES or pathname.startswith(BANKID_SIGN_IN_PREFIX) or pathname.startswith(TOKEN_API_PREFIXES)


def auth_unavailable_api_response(retry_after_seconds: float | None) -> JSONResponse:
  """503 for an API request whose session could not be checked."""
  wait = _retry_seconds(retry_after_seconds)
  return JSONResponse(
    {"error": {"code": AUTH_UNAVAILABLE_CODE, "message": MESSAGE_SV, "message_en": MESSAGE_EN}},
    status_code=503,
    headers={"Retry-After": str(wait), "Cache-Control": "no-store"},
  )


_PAGE_STYLE = (
  "body{margin:0;font-family:system-ui,sans-serif;background:#fff;color:#111}"
  + "main{max-width:28rem;margin:20vh auto 0;padding:0 1.5rem}"
  + "h1{font-size:1.25rem;font-weight:600}"
  + "p{line-height:1.5}"
  + "a{color:inherit}"
  + "@media(prefers-color-scheme:dark){body{background:#111;color:#eee}}"
)


def auth_unavailable_page_response(retry_after_seconds: float | None, locale: Literal["sv", "en"]) -> HTMLResponse:
  """503 page for a protected page whose session could not be checked. Plain HTML with no script and no app chrome,
  on any brand's host: it reloads itself after the wait (a meta refresh, which the CSP does not restrict) and offers
  the same reload as a link; an empty href is the current URL, so nothing from the request is written into it."""
  wait = _retry_seconds(retry_after_seconds)
  if locale == "en":
    title = "Try again in a moment"
    body = "We could not check your sign-in right now. You are still signed in and nothing is lost."
    reload = f"This page reloads by itself in {wait} seconds."
    action = "Reload now"
  else:
    title = "Försök igen om en stund"
    body = "Vi kunde inte kontrollera din inloggning just nu. Du är fortfarande inloggad och inget har gått förlorat."
    reload = f"Sidan laddas om av sig själv om {wait} sekunder."
    action = "Ladda om nu"
  html = f"""<!doctype html>
<html lang="{locale}" translate="no">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta http-equiv="refresh" content="{wait}">
<title>{title}</title>
<style>{_PAGE_STYLE}</style>
</head>
<body>
<main>
<h1>{title}</h1>
<p>{body}</p>
<p>{reload}</p>
<p><a href="">{action}</a></p>
</main>
</body>
</html>"""
  return HTMLResponse(
    html,
    status_code=503,
    headers={"Content-Type": "text/html; charset=utf-8", "Retry-After": str(wait), "Cache-Control": "no-store"},
  )
