"""Resend email service; port of src/extensions/general/email/lib/resend-service.ts.

The SDK's calls go over httpx (`resend_request`, which answers the SDK's `{data, error}`). The platform sender is
FORTKNOX_MAIL_FROM, whose address is Accounted's RESEND_FROM_EMAIL and whose name its getBranding().appName, as in
api.mailer.smtp; both providers build the same From header, so there is one builder.
"""

import base64
from email.utils import parseaddr
from typing import Any

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.mailer.smtp import address_list, build_smtp_from_header
from api.settings import Settings, settings
from api.supplier_invoices.resend_inbound import ResendResult, resend_request

log = create_logger("email")

_UNCONFIGURED_FROM = "noreply@localhost"
# The shipped FORTKNOX_MAIL_FROM is a placeholder too: a deployment still on it has set no sender (the TS's unset
# RESEND_FROM_EMAIL). SMTP keeps sending from it, which is what local Mailpit uses.
_PLACEHOLDER_SENDERS = frozenset({_UNCONFIGURED_FROM, parseaddr(Settings.model_fields["MAIL_FROM"].default)[1]})


def build_from_header(*, from_name: str | None = None, from_: tuple[str, str] | None = None, from_address: str | None = None) -> str:
  """buildFromHeader: the company's own verified sender, a verified brand address, else the platform sender."""
  app_name, from_email = parseaddr(settings.MAIL_FROM)
  return build_smtp_from_header(
    default_from_email=from_email or _UNCONFIGURED_FROM, app_name=app_name or "Fortknox", from_name=from_name, from_=from_, from_address=from_address
  )


def is_definite_rejection(error: dict[str, Any]) -> bool:
  """Whether Resend refused the request, so nothing went out: a 4xx answer. Not 409, an idempotency conflict (the first
  request with this key may still be sending, or was taken with another body), and not a missing status: a request that
  got no answer at all has statusCode None, and Resend may have taken the mail. A 5xx can come after it was accepted."""
  status = error.get("statusCode")
  return isinstance(status, int) and 400 <= status < 500 and status != 409


def platform_sender_idempotency_key(key: str) -> str:
  """The idempotency key of the retry as the platform sender: a different request, so a key of its own."""
  return f"{key}:platform-sender"


def _payload(options: SendEmailOptions) -> dict[str, Any]:
  """The REST body the SDK built: absent fields left out, attachment bytes as base64."""
  fields: dict[str, Any] = {
    "to": address_list(options.to),
    "cc": address_list(options.cc) or None,
    "bcc": address_list(options.bcc) or None,
    "subject": options.subject,
    "html": options.html,
    "text": options.text,
    "reply_to": options.reply_to,
  }
  if options.attachments:
    fields["attachments"] = [
      {
        "filename": a.filename,
        "content": a.content if isinstance(a.content, str) else base64.b64encode(a.content).decode(),
        **({"content_type": a.content_type} if a.content_type else {}),
      }
      for a in options.attachments
    ]
  return {k: v for k, v in fields.items() if v is not None}


class ResendEmailService:
  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    if not self.is_configured():
      return SendEmailResult(success=False, error="Email service is not configured", outcome_unknown=False)

    from_ = (options.from_.name, options.from_.address) if options.from_ else None
    sender = build_from_header(from_name=options.from_name, from_=from_, from_address=options.from_address)
    platform_from = build_from_header(from_name=options.from_name)
    key = options.idempotency_key

    attempted = False
    try:
      payload = _payload(options)

      async def send(from_header: str, idempotency_key: str | None) -> ResendResult:
        return await resend_request("POST", "/emails", json={"from": from_header, **payload}, idempotency_key=idempotency_key)

      attempted = True
      response = await send(sender, key)

      # A company's own sending domain can stop being accepted after the fact (DKIM removed, Resend flipped the domain
      # to failed before the webhook or a manual re-check caught up). When Resend refused the send, nothing went out:
      # retry once as the platform sender rather than letting every invoice for that company fail. Never on an answer
      # that may hide a sent mail (the retry could deliver it twice), nor on a rate or quota limit, which is not about
      # the sender.
      if response.error and sender != platform_from and is_definite_rejection(response.error) and response.error.get("statusCode") != 429:
        log.warn(
          "Resend rejected the company sender, retrying as the platform sender",
          {"from": sender, "error": response.error.get("message"), "statusCode": response.error.get("statusCode")},
        )
        response = await send(platform_from, platform_sender_idempotency_key(key) if key else None)

      if response.error:
        log.error("Resend error:", response.error)
        return SendEmailResult(success=False, provider="resend", error=response.error.get("message"), outcome_unknown=not is_definite_rejection(response.error))
      return SendEmailResult(success=True, provider="resend", message_id=(response.data or {}).get("id"))
    except Exception as error:
      log.error("Failed to send email:", error)  # noqa: TRY400 (the TS log line)
      # Raised while a request was out: it may have been taken.
      return SendEmailResult(success=False, provider="resend", error=error_message(error) or "Unknown error", outcome_unknown=attempted)

  def is_configured(self) -> bool:
    from_email = parseaddr(settings.MAIL_FROM)[1]
    return bool(settings.RESEND_API_KEY) and "@" in from_email and from_email not in _PLACEHOLDER_SENDERS
