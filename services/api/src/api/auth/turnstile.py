"""Server-side Cloudflare Turnstile verification for the anonymous auth routes (POST /auth/signup and
/auth/password-reset).

Accounted forwarded the browser's token to GoTrue, which verified it against Cloudflare with the secret configured in
Supabase Auth, and refused the call with code `captcha_failed` (400). Auth0's Authentication API verifies no
Turnstile token, so the API does it before calling Auth0, with GoTrue's code, status and messages. Without
FORTKNOX_TURNSTILE_SECRET_KEY the check is off, as GoTrue's was without a configured secret (the rollout state the
browser's turnstile.ts describes).
"""

import httpx
import structlog

from api.auth.identity import IdentityError

log = structlog.get_logger("auth/turnstile")

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


async def siteverify(form: dict[str, str]) -> dict:
  """Cloudflare's siteverify answer for the form (secret, response, remoteip)."""
  async with httpx.AsyncClient(timeout=10.0) as client:
    response = await client.post(SITEVERIFY_URL, data=form)
  return response.json()


def turnstile_enabled() -> bool:
  from api.settings import settings

  return bool(settings.TURNSTILE_SECRET_KEY.strip())


async def verify_turnstile(token: str | None, remote_ip: str | None = None) -> None:
  """Raise IdentityError(captcha_failed, 400) unless Turnstile accepts `token`; a no-op while unconfigured."""
  from api.settings import settings

  if not turnstile_enabled():
    return
  if not token:
    raise IdentityError("captcha protection: request disallowed (no captcha response (captcha_token) found in request)", code="captcha_failed", status=400)
  form = {"secret": settings.TURNSTILE_SECRET_KEY.strip(), "response": token}
  if remote_ip:
    form["remoteip"] = remote_ip
  try:
    payload = await siteverify(form)
  except Exception as e:
    log.warning("turnstile siteverify failed", error=repr(e))
    raise IdentityError("captcha verification process failed", code="captcha_failed", status=400) from e
  if payload.get("success") is not True:
    codes = ",".join(str(c) for c in payload.get("error-codes") or [])
    raise IdentityError(f"captcha protection: request disallowed ({codes})", code="captcha_failed", status=400)
