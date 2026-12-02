"""Anonymous auth routes: POST /auth/signup and POST /auth/password-reset (ports of src/app/api/auth/signup/route.ts
and password-reset/route.ts).

Signup: email+password account creation, server-side so the invite-only brand-domain gate (brand_signup_gate) cannot
be bypassed. Accounted called GoTrue's signUp; Fortknox calls Auth0's /dbconnections/signup through the identity
provider, after verifying the Turnstile token itself (GoTrue verified it; Auth0 does not). The confirmation link lands
on the originating host's /auth/callback (resolved through tenancy's trusted-app-origin), with a same-origin `next`.
Auth0's answer for an address that already has an account maps to status 'duplicate', as GoTrue's obfuscated one did.

Password reset: a recovery mail whose callback is resolved against the brands table; an unknown address answers 200
like a known one. Auth0's own reset mail cannot carry that callback, so the API creates a Management API
password-change ticket and sends the mail itself under the resolved host's brand (send_recovery_mail). A failed brands
lookup is a 503 on both routes, never a canonical fallback.

Anonymous by design: no session exists at signup or reset time. Errors use the canonical envelope with GoTrue's code
and a Swedish/English message from get_error_message, at the provider's status (400 when it has none).
"""

import hashlib
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import rate_limit_http
from api.auth.brand_signup_gate import evaluate_brand_signup_gate, read_invite_token_from_cookie_header
from api.auth.email_hook import AuthMail, AuthMailError, MailBrand, build_action_url, deliver_auth_mails, parse_url, resolve_mail_brand
from api.auth.identity import IdentityError, identity_provider
from api.auth.safe_return_to import safe_return_to
from api.auth.turnstile import verify_turnstile
from api.common.error_messages import get_error_message
from api.common.validate import ValidationFailed, validate_body
from api.common.whatwg_url import url_origin
from api.common.zod import ZodModel, ZString, email, max_len, min_len, trim
from api.companies import service as companies_service
from api.companies.service import BrandLookupFailedError
from api.postgres import DBSession
from api.users.service import user_service
from api.workspace.legal import record_signup_acceptances

signup_log = structlog.get_logger("auth-signup")
reset_log = structlog.get_logger("auth-password-reset")

router = APIRouter(tags=["auth"])


def _lower(value: Any) -> Any:
  return value.lower() if isinstance(value, str) else value


# z.string().trim().toLowerCase().max(320).pipe(z.string().email()); before validators run last-listed first.
type NormalizedEmail = Annotated[ZString, BeforeValidator(_lower), trim(), max_len(320), email()]


class SignupBody(ZodModel):
  email: NormalizedEmail
  password: Annotated[ZString, min_len(8), max_len(256)]
  captchaToken: Annotated[ZString, max_len(4096)] | None = None
  # Post-signup resume path (MCP OAuth consent); same-origin enforced.
  next: Annotated[ZString, max_len(2048)] | None = None
  # Fortknox: the invite cookie's value, sent by the register page because a cross-origin API never receives the
  # cookie (dev's two ports, the api. subdomain). The Cookie header stays the fallback for a same-origin caller.
  invite_token: Annotated[ZString, max_len(4096)] | None = None


class PasswordResetBody(ZodModel):
  email: NormalizedEmail
  captchaToken: Annotated[ZString, max_len(4096)] | None = None


BRAND_LOOKUP_FAILED = {
  "error": {
    "code": "brand_lookup_failed",
    "message": "Tillfälligt fel. Försök igen om en stund.",
    "message_en": "Temporary error. Please try again shortly.",
  }
}


def _forwarded_host(request: Request) -> str:
  return request.headers.get("x-forwarded-host") or request.headers.get("host") or ""


def _client_ip(request: Request) -> str | None:
  from api.rate_limit import client_ip

  return client_ip(request.scope)


def _auth_error(error: IdentityError) -> JSONResponse:
  sv = get_error_message(error, context="auth", locale="sv")
  en = get_error_message(error, context="auth", locale="en")
  return JSONResponse(
    {"error": {"code": error.code or "auth_error", "message": sv, "message_en": en}},
    status_code=error.status if error.status and error.status >= 400 else 400,
  )


@router.post("/auth/signup", summary="Create an email+password account")
async def signup(request: Request, session: DBSession) -> JSONResponse:
  try:
    body = await validate_body(request, SignupBody)
  except ValidationFailed as failed:
    return failed.response

  host = _forwarded_host(request)
  # The invite cookie is set by /invite/[token] before it redirects to /register; the page sends its value.
  invite_token = body.invite_token or read_invite_token_from_cookie_header(request.headers.get("cookie"))

  gate = await evaluate_brand_signup_gate(session, host=host, email=body.email, invite_token=invite_token)
  if not gate.allowed and gate.lookup_failed:
    return JSONResponse(BRAND_LOOKUP_FAILED, status_code=503)
  if not gate.allowed:
    return JSONResponse(
      {
        "error": {
          "code": "signup_not_allowed",
          "message": "Registrering på den här domänen kräver inbjudan.",
          "message_en": "Signing up on this domain requires an invitation.",
        }
      },
      status_code=403,
    )

  # Confirmation links land on the ORIGINATING host, resolved through the brands registry.
  callback = f"{await companies_service.resolve_trusted_app_origin(host)}/auth/callback"
  next_path = safe_return_to(body.next, "/")
  if next_path != "/":
    callback = f"{callback}?{urlencode({'next': next_path})}"

  try:
    await verify_turnstile(body.captchaToken, _client_ip(request))
    outcome = await identity_provider().signup(body.email, body.password, redirect_to=callback)
  except IdentityError as error:
    signup_log.warning("signUp rejected", status=error.status, code=error.code)
    return _auth_error(error)

  # The register page says creating an account accepts the terms and the DPA: record it for a new account (a
  # duplicate created nothing). There is no session before the mail is clicked, so the account's users row (where
  # GoTrue's signUp had written auth.users) is created here for the acceptance rows to point at. Never fails the
  # signup; a failed write is logged with the user id.
  if outcome.status != "duplicate" and outcome.sub:
    await _record_signup_acceptances(session, outcome.sub, body.email)

  return JSONResponse({"data": {"status": outcome.status}})


async def _record_signup_acceptances(session: AsyncSession, sub: str, address: str) -> None:
  user_id = None
  try:
    async with session.begin_nested():
      user_id = (await user_service.get_or_create_by_sub(session, sub, address, email_verified=False)).id
      await record_signup_acceptances(session, user_id)
  except Exception as e:
    signup_log.error("signup acceptance not recorded", userId=str(user_id) if user_id else None, reason=repr(e))


@router.post("/auth/password-reset", summary="Request a password recovery mail")
async def password_reset(request: Request) -> JSONResponse:
  try:
    body = await validate_body(request, PasswordResetBody)
  except ValidationFailed as failed:
    return failed.response

  try:
    redirect_to = await companies_service.build_password_reset_redirect_to(companies_service.request_host(request.headers, str(request.url)))
  except BrandLookupFailedError:
    return JSONResponse(BRAND_LOOKUP_FAILED, status_code=503)

  origin = url_origin(redirect_to) or companies_service.get_canonical_app_origin()
  try:
    brand = await resolve_mail_brand(origin)
  except AuthMailError:
    return JSONResponse(BRAND_LOOKUP_FAILED, status_code=503)

  try:
    await verify_turnstile(body.captchaToken, _client_ip(request))
    await send_recovery_mail(body.email, origin=origin, redirect_to=redirect_to, brand=brand)
  except IdentityError as error:
    reset_log.warning("resetPasswordForEmail rejected", status=error.status, code=error.code)
    return _auth_error(error)

  return JSONResponse({"data": {"status": "sent"}})


# GoTrue's per-user recovery mail frequency (its SMTP max_frequency default) and its refusal inside the window.
RECOVERY_MAIL_WINDOW_MS = 60_000
RECOVERY_MAIL_KEY_PREFIX = "auth:recovery-mail-sent"
RECOVERY_RATE_LIMITED = "For security purposes, you can only request this after 60 seconds."


async def send_recovery_mail(email: str, *, origin: str, redirect_to: str, brand: MailBrand) -> None:
  """GoTrue's resetPasswordForEmail(email, { redirectTo }) on Auth0 (DECISIONS 2026-11-16): the account's email
  identity gets a password-change ticket whose landing is the resolved origin's login page, and the recovery mail is
  sent by the API under the origin's brand, linking to the origin's /auth/callback (redirect_to) with the ticket as
  token_hash, as every auth mail does. An address with no email identity gets no mail and the same answer. Raises
  IdentityError in GoTrue's vocabulary (over_email_send_rate_limit 429, unexpected_failure 500)."""
  provider = identity_provider()
  account = next((u for u in await provider.find_users_by_email(email) if any(i.provider == "email" for i in u.identities)), None)
  if account is None:
    return
  # Auth0 lists the primary identity first; a linked email identity behind another provider is named explicitly.
  email_identity = next(i for i in account.identities if i.provider == "email")
  linked = email_identity if account.identities[0] is not email_identity else None

  # GoTrue's recovery_sent_at: refused while a mail went out to this address less than 60 s ago, stamped only once
  # the mail was sent (a failed ticket or send leaves the address free to retry). Fails open without Redis.
  redis = rate_limit_http.get_redis()
  sent_key = f"{RECOVERY_MAIL_KEY_PREFIX}:{hashlib.sha256(email.encode()).hexdigest()}"
  if redis is not None and await redis.exists(sent_key):
    raise IdentityError(RECOVERY_RATE_LIMITED, code="over_email_send_rate_limit", status=429)

  ticket_url = await provider.create_password_reset_ticket(account.sub, result_url=f"{origin}/login", identity=linked)
  ticket = dict(parse_qsl(urlsplit(ticket_url).query)).get("ticket")
  if not ticket:
    reset_log.error("password-change ticket without a ticket id")
    raise IdentityError("Error sending recovery email", code="unexpected_failure", status=500)

  mail = AuthMail(to=email, action_type="recovery", action_url=build_action_url(origin, parse_url(redirect_to), ticket, "recovery"))
  try:
    await deliver_auth_mails(brand, [mail])
  except AuthMailError as e:
    raise IdentityError("Error sending recovery email", code="unexpected_failure", status=500) from e
  if redis is not None:
    await redis.set(sent_key, "1", px=RECOVERY_MAIL_WINDOW_MS)
