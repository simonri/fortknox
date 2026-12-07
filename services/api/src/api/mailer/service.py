"""Email service interface; port of src/lib/email/service.ts.

Core defines the contract. The email integration (channels: Accounted's Resend extension, Fortknox's SMTP
adapter) registers a real implementation. Without it a no-op service is used, and email-dependent features
degrade gracefully.
"""

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True, slots=True)
class EmailFrom:
  name: str
  address: str


@dataclass(frozen=True, slots=True)
class EmailAttachment:
  filename: str
  content: bytes | str
  content_type: str | None = None


@dataclass(frozen=True, slots=True)
class SendEmailOptions:
  to: str | list[str]
  subject: str
  html: str
  cc: str | list[str] | None = None
  bcc: str | list[str] | None = None
  text: str | None = None
  reply_to: str | None = None
  from_name: str | None = None
  # Explicit From address. Only ever set by api.mailer.brand_sender for brands whose sender domain is VERIFIED.
  # When absent, the provider sends from its default address (FORTKNOX_MAIL_FROM) with from_name as display name.
  from_address: str | None = None
  # Explicit From identity (the company's own verified sending domain). When set, the provider sends as
  # "<name> <address>" instead of the platform sender; from_name is ignored. Callers obtain it from
  # resolve_invoice_sender(): never build one from raw user input.
  from_: EmailFrom | None = None
  attachments: list[EmailAttachment] = field(default_factory=list)
  # The same key on a second request makes the provider answer the first one's result instead of sending again
  # (Resend keeps it 24 hours). A provider without the concept (SMTP) ignores it.
  idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class SendEmailResult:
  success: bool
  provider: str | None = None
  message_id: str | None = None
  error: str | None = None
  # On a failure: True when the mail may have gone out anyway (no answer, a server error after the provider took it,
  # an idempotency conflict); False when the provider refused it, so nothing went out. None: the service cannot tell,
  # and a caller that must not send twice reads it as unknown.
  outcome_unknown: bool | None = None


class EmailService(Protocol):
  async def send_email(self, options: SendEmailOptions) -> SendEmailResult: ...

  def is_configured(self) -> bool: ...


class NoopEmailService:
  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    return SendEmailResult(success=False, error="Email service not configured")

  def is_configured(self) -> bool:
    return False


_email_service: EmailService = NoopEmailService()


def get_email_service() -> EmailService:
  """The registered service. Synchronous where the TS awaits whenInitialized(): api.common.init registers it at
  startup, before any request or job runs (DECISIONS platform.delta.04)."""
  return _email_service


def register_email_service(service: EmailService) -> None:
  global _email_service
  _email_service = service
