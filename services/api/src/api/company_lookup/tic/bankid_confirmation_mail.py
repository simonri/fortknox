"""The confirmation mail a BankID signup sends to the typed address (port of src/extensions/general/tic/lib/bankid-confirmation-mail.ts).

The link travels only by mail, branded per the requesting host like every other auth mail; the browser never sees the token. Accounted mailed
a magic link that signed the clicker in and confirmed the address. Here it is an Auth0 email-verification ticket, carried in the same
/auth/callback link: the click verifies the address at Auth0 and lands on the login page, where the next BankID login promotes the pending
identity (api.auth.callback.reconcile_pending_bankid_identity)."""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from api.auth.identity import IdentityError, identity_provider
from api.common.logger import create_logger
from api.companies import service as companies
from api.companies.service import BrandLookupFailedError
from api.mailer.auth_templates import build_auth_email
from api.mailer.brand_sender import get_sender_for_brand
from api.mailer.service import SendEmailOptions, get_email_service

log = create_logger("tic/bankid-confirmation-mail")


@dataclass(frozen=True, slots=True)
class BankIdConfirmationMail:
  """What became of the mail; `step` names what failed."""

  ok: bool
  step: Literal["resolve_origin", "generate_link", "send"] | None = None
  message: str | None = None


def build_confirmation_url(origin: str, token_hash: str) -> str:
  """The verify link on an already-trusted application origin, never on a raw host. The web's /auth/callback spends the token on a click."""
  return f"{origin}/auth/callback?{urlencode({'token_hash': token_hash, 'type': 'magiclink'})}"


async def send_bankid_signup_confirmation(*, sub: str, email: str, host: str) -> BankIdConfirmationMail:
  """Mail the account behind `sub` the link that proves `email` (trimmed, lower-cased), in the brand of `host` (the forwarded host, '' when
  unknown).

  The destination is resolved before a ticket is made. An unknown host falls back to the canonical origin; an unreadable brands table
  refuses, and the caller rolls the signup back so the person can retry."""
  try:
    origin = await companies.resolve_trusted_app_origin(host)
  except BrandLookupFailedError as error:
    return BankIdConfirmationMail(ok=False, step="resolve_origin", message=str(error))

  # The second registry read can fail after the first succeeded: platform-branded mail must not carry a brand link. On the canonical origin
  # a failed read is the platform sender either way.
  result = await companies.resolve_brand_result_by_host(urlsplit(origin).hostname or "")
  if result.lookup_failed and origin != companies.get_canonical_app_origin():
    return BankIdConfirmationMail(ok=False, step="resolve_origin", message=f"brand lookup failed for {origin}")
  brand = result.brand

  try:
    ticket_url = await identity_provider().create_email_verification_ticket(sub, result_url=f"{origin}/login")
  except Exception as error:
    code = error.code if isinstance(error, IdentityError) else None
    log.error("generateLink failed for bankid confirmation mail", {"code": code, "message": str(error)})  # noqa: TRY400 (the TS log line)
    return BankIdConfirmationMail(ok=False, step="generate_link", message=str(error))
  ticket = dict(parse_qsl(urlsplit(ticket_url).query)).get("ticket")
  if not ticket:
    log.error("generateLink failed for bankid confirmation mail", {"message": "email-verification ticket without a ticket id"})
    return BankIdConfirmationMail(ok=False, step="generate_link")

  sender = get_sender_for_brand(brand)
  mail = build_auth_email(
    action_type="bankid_signup",
    app_name=brand.app_name if brand is not None else companies.get_branding().app_name,
    action_url=build_confirmation_url(origin, ticket),
  )
  sent = await get_email_service().send_email(
    SendEmailOptions(
      to=email,
      subject=mail.subject,
      html=mail.html,
      text=mail.text,
      from_name=sender.from_name,
      from_address=sender.from_address,
      reply_to=sender.reply_to,
    )
  )
  if not sent.success:
    log.error("bankid confirmation mail send failed", {"message": sent.error or "unknown"})
    return BankIdConfirmationMail(ok=False, step="send", message=sent.error)
  return BankIdConfirmationMail(ok=True)
