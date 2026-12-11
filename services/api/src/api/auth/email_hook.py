"""POST /auth/email-hook: the auth-mail sender (port of src/app/api/auth/email-hook/route.ts, Supabase's Send Email
hook).

Accounted pointed GoTrue's Send Email hook here, and every auth mail (signup confirmation, recovery, magic link,
invite, email change, reauthentication) went out through the platform email service, branded per the trusted
redirect_to host. Fortknox keeps the endpoint and its contract unchanged: an Auth0 custom email provider Action posts
the same payload (`user` + `email_data`), signed with Standard Webhooks under FORTKNOX_AUTH_EMAIL_HOOK_SECRET
(the Action's translation is on the switch-on list, FOLLOWUPS), and the API's own email change (POST /account/email)
sends its two confirmations through `send_auth_mails` below.

Unauthenticated by design: authenticity is the signature over the raw body. The signature proves who sent the
payload, not that its destination should be followed, so redirect_to is resolved again through tenancy's
trusted-app-origin, and anything this deployment does not serve gets a canonical link. Availability-critical: an
internal failure is a 500 so the sender retries; success is 200 {}.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.common.js_json import json_parse
from api.common.whatwg_url import url_hostname, url_origin
from api.companies import service as companies_service
from api.companies.service import BrandLookupFailedError
from api.mailer.auth_templates import build_auth_email
from api.mailer.brand_sender import BrandSender, get_sender_for_brand
from api.mailer.service import SendEmailOptions, get_email_service
from api.mailer.standard_webhook import verify_standard_webhook_signature

log = structlog.get_logger("auth-email-hook")

router = APIRouter(tags=["auth"])

# Types the /auth/callback confirm step accepts; unknown action types fall back to 'email'.
VERIFY_TYPES = {"signup", "recovery", "magiclink", "invite", "email_change", "email"}

_FORM_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789*-._")


def _form_encode(value: str) -> str:
  """application/x-www-form-urlencoded as URLSearchParams serializes it."""
  out: list[str] = []
  for ch in value:
    if ch in _FORM_SAFE:
      out.append(ch)
    elif ch == " ":
      out.append("+")
    else:
      out.extend(f"%{b:02X}" for b in ch.encode("utf-8", "surrogatepass"))
  return "".join(out)


@dataclass(frozen=True, slots=True)
class ParsedUrl:
  """The parts of a WHATWG URL the link builder reads."""

  origin: str
  pathname: str
  search: str  # "" or "?..."
  hash: str  # "" or "#..."


def parse_url(value: str) -> ParsedUrl | None:
  """`new URL(value)` for http(s), or None where it throws (or carries credentials, which no flow of ours sends)."""
  origin = url_origin(value)
  if origin is None or origin == "null":
    return None
  parts = urlsplit(value.strip())
  return ParsedUrl(
    origin=origin,
    pathname=parts.path or "/",
    search=f"?{parts.query}" if parts.query else "",
    hash=f"#{parts.fragment}" if parts.fragment else "",
  )


def _has_credentials(value: str) -> bool:
  parts = urlsplit(value.strip())
  authority = parts.netloc
  return "@" in authority


def _with_params(base: str, search: str, hash_: str, params: list[tuple[str, str]]) -> str:
  """`url.searchParams.set(k, v)` for each pair: existing pairs re-serialized, a set key replaced in place."""
  pairs = parse_qsl(search[1:], keep_blank_values=True) if search else []
  for key, value in params:
    if any(k == key for k, _ in pairs):
      first = next(i for i, (k, _) in enumerate(pairs) if k == key)
      pairs = [p for i, p in enumerate(pairs) if p[0] != key or i == first]
      pairs[first] = (key, value)
    else:
      pairs.append((key, value))
  query = "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in pairs)
  return f"{base}{'?' + query if query else ''}{hash_}"


def build_action_url(origin: str, redirect_url: ParsedUrl | None, token_hash: str, action_type: str) -> str:
  """The verify URL on the originating host (token_hash pattern): /auth/callback holds the token_hash until the user
  clicks on /auth/confirm (apps/web lib/auth/confirm-link.ts), then spends it and honours `next`. redirect_to's own
  query is kept when it already points at /auth/callback, else its path becomes `next`."""
  verify_type = action_type if action_type in VERIFY_TYPES else "email"
  if redirect_url is not None and redirect_url.pathname == "/auth/callback":
    base, search, hash_ = f"{redirect_url.origin}{redirect_url.pathname}", redirect_url.search, redirect_url.hash
    extra: list[tuple[str, str]] = []
  else:
    base, search, hash_ = f"{origin}/auth/callback", "", ""
    extra = []
    if redirect_url is not None:
      next_path = redirect_url.pathname + redirect_url.search
      if next_path and next_path != "/":
        extra.append(("next", next_path))
  return _with_params(base, search, hash_, [*extra, ("token_hash", token_hash), ("type", verify_type)])


async def resolve_redirect(requested: str | None) -> tuple[str, ParsedUrl | None]:
  """The trusted origin and the requested redirect_to when it sits on that origin. Raises BrandLookupFailedError
  when the brands table cannot be read."""
  requested_url = parse_url(requested) if requested else None
  # URL.origin drops userinfo: a credential-bearing redirect is untrusted outright.
  if requested_url is not None and requested is not None and _has_credentials(requested):
    log.warning("redirect_to carries credentials; linking to the canonical origin", host=url_hostname(requested))
    requested_url = None
  origin = await companies_service.resolve_trusted_app_origin(requested_url.origin if requested_url else None)
  if requested_url is not None and requested_url.origin == origin:
    return origin, requested_url
  if requested_url is not None:
    log.warning("redirect_to origin is not a served host; linking to the canonical origin", host=url_hostname(requested_url.origin))
  return origin, None


@dataclass(frozen=True, slots=True)
class AuthMail:
  to: str
  action_type: str
  action_url: str | None = None
  otp_code: str | None = None


class AuthMailError(Exception):
  """A mail could not be sent (or its brand not read): the hook answers 500 so the sender retries."""


@dataclass(frozen=True, slots=True)
class MailBrand:
  """Who an origin's auth mails come from: the brand's sender and app name, or the platform's."""

  sender: BrandSender
  app_name: str


async def resolve_mail_brand(origin: str) -> MailBrand:
  """The brand of the origin's host. A brand host whose row cannot be read right now raises AuthMailError (never
  platform-branded mail carrying a brand link); on the canonical origin a failed read is the platform sender either
  way."""
  brand_result = await companies_service.resolve_brand_result_by_host(url_hostname(origin) or "")
  if brand_result.lookup_failed and origin != companies_service.get_canonical_app_origin():
    log.error("brand lookup failed for the resolved origin", origin=origin)
    raise AuthMailError("Origin lookup failed")
  brand = brand_result.brand
  return MailBrand(
    sender=get_sender_for_brand(brand),
    app_name=brand.app_name if brand is not None else companies_service.get_branding().app_name,
  )


async def deliver_auth_mails(brand: MailBrand, mails: list[AuthMail]) -> None:
  """Build and send the mails under a resolved brand. Raises AuthMailError on the first failed send."""
  service = get_email_service()
  for mail in mails:
    built = build_auth_email(action_type=mail.action_type, app_name=brand.app_name, action_url=mail.action_url, otp_code=mail.otp_code)
    result = await service.send_email(
      SendEmailOptions(
        to=mail.to,
        subject=built.subject,
        html=built.html,
        text=built.text,
        from_name=brand.sender.from_name,
        from_address=brand.sender.from_address,
        reply_to=brand.sender.reply_to,
      )
    )
    if not result.success:
      log.error("auth mail send failed", actionType=mail.action_type, error=result.error or "unknown")
      raise AuthMailError("Send failed")


async def send_auth_mails(origin: str, mails: list[AuthMail]) -> None:
  """Brand the mails from the origin's host (resolve_mail_brand) and send them (deliver_auth_mails)."""
  await deliver_auth_mails(await resolve_mail_brand(origin), mails)


def _str(value: Any) -> str | None:
  return value if isinstance(value, str) and value else None


@router.post("/auth/email-hook", summary="Send an auth mail (signed Standard Webhooks call)")
async def email_hook(request: Request) -> JSONResponse:
  from api.settings import settings

  secret = settings.AUTH_EMAIL_HOOK_SECRET
  if not secret:
    log.error("FORTKNOX_AUTH_EMAIL_HOOK_SECRET is not configured")
    return JSONResponse({"error": "Hook not configured"}, status_code=500)

  raw_body = (await request.body()).decode("utf-8", "replace")
  verified = verify_standard_webhook_signature(
    secret=secret,
    payload=raw_body,
    id=request.headers.get("webhook-id"),
    timestamp=request.headers.get("webhook-timestamp"),
    signature=request.headers.get("webhook-signature"),
  )
  if not verified:
    return JSONResponse({"error": "Invalid signature"}, status_code=401)

  try:
    payload = json_parse(raw_body)
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid payload"}, status_code=400)
  if not isinstance(payload, dict):
    payload = {}

  email_data = payload.get("email_data") if isinstance(payload.get("email_data"), dict) else {}
  user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
  action_type = _str(email_data.get("email_action_type")) or ""
  recipient = _str(user.get("email"))
  if not recipient:
    return JSONResponse({"error": "Missing recipient"}, status_code=400)

  try:
    origin, redirect_url = await resolve_redirect(_str(email_data.get("redirect_to")))
  except BrandLookupFailedError as e:
    log.error("brand lookup failed while resolving redirect_to", host=e.host)  # noqa: TRY400 - the TS log.error
    return JSONResponse({"error": "Origin lookup failed"}, status_code=500)
  # The brand is settled before the payload's tokens are checked, as in the TS: a brand row that cannot be read
  # right now is a 500 (the sender retries) whatever else the payload lacks.
  try:
    brand = await resolve_mail_brand(origin)
  except AuthMailError as e:
    return JSONResponse({"error": str(e)}, status_code=500)

  mails: list[AuthMail] = []
  token_hash = _str(email_data.get("token_hash"))
  if action_type == "reauthentication":
    token = _str(email_data.get("token"))
    if not token:
      return JSONResponse({"error": "Missing token"}, status_code=400)
    mails.append(AuthMail(to=recipient, action_type=action_type, otp_code=token))
  elif action_type == "email_change":
    # Secure email change: TWO mails. GoTrue's documented reversal: token_hash confirms at the NEW address,
    # token_hash_new at the CURRENT one.
    if not token_hash:
      return JSONResponse({"error": "Missing token_hash"}, status_code=400)
    new_email = _str(user.get("new_email")) or _str(user.get("email_new")) or recipient
    mails.append(AuthMail(to=new_email, action_type="email_change", action_url=build_action_url(origin, redirect_url, token_hash, "email_change")))
    token_hash_new = _str(email_data.get("token_hash_new"))
    if token_hash_new:
      mails.append(
        AuthMail(to=recipient, action_type="email_change_current", action_url=build_action_url(origin, redirect_url, token_hash_new, "email_change"))
      )
  else:
    if not token_hash:
      return JSONResponse({"error": "Missing token_hash"}, status_code=400)
    mails.append(AuthMail(to=recipient, action_type=action_type, action_url=build_action_url(origin, redirect_url, token_hash, action_type)))

  try:
    await deliver_auth_mails(brand, mails)
  except AuthMailError as e:
    return JSONResponse({"error": str(e)}, status_code=500)

  return JSONResponse({})
