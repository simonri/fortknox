"""The response helpers of the /auth/* session routes (port of src/lib/auth/auth-route-helpers.ts).

Accounted's helpers served the routes that replaced the browser's direct GoTrue calls once the session cookie became
HttpOnly. Fortknox keeps the ones its live session routes answer with: the canonical envelope with a Swedish and an
English message (`auth_error`), a provider refusal in that envelope keyed on GoTrue's code (`gotrue_error_response`)
and the no-store success (`auth_ok`). The rest served routes whose work is Universal Login's under Auth0
(DECISIONS 2026-12-06): the login-CSRF guard (a bearer-token request cannot be forged by a form post, the 2026-12-02
logout rule), the per-network and per-address limits of the sign-in routes, the auth-method hint cookie written at
sign-in (the SPA writes it, 2026-12-05) and the step-up answer of a fresh sign-in.
"""

from typing import Any

from fastapi.responses import JSONResponse

from api.common.error_messages import get_error_message

NO_STORE = {"Cache-Control": "no-store"}


def auth_error(status: int, code: str, message: str, message_en: str) -> JSONResponse:
  """The canonical error envelope, with a Swedish and an English message."""
  return JSONResponse({"error": {"code": code, "message": message, "message_en": message_en}}, status_code=status, headers=NO_STORE)


def gotrue_error_response(error: Any, fallback_status: int = 400) -> JSONResponse:
  """A provider refusal (GoTrue's code, status and message; api.auth.identity.IdentityError) as the canonical
  envelope. The code is the provider's own, which classify_auth_error on the pages keys on; the messages are localised
  through get_error_message like every other auth surface."""
  status = getattr(error, "status", None)
  code = getattr(error, "code", None)
  return auth_error(
    status if isinstance(status, int) and 400 <= status < 600 else fallback_status,
    code if isinstance(code, str) and code else "auth_error",
    get_error_message(error, context="auth", locale="sv"),
    get_error_message(error, context="auth", locale="en"),
  )


def auth_ok(data: Any, status: int = 200) -> JSONResponse:
  """JSON success with the no-store header every auth answer carries."""
  return JSONResponse({"data": data}, status_code=status, headers=NO_STORE)
