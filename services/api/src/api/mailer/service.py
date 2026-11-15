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


@dataclass(frozen=True, slots=True)
class SendEmailResult:
  success: bool
  provider: str | None = None
  message_id: str | None = None
  error: str | None = None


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
  return _email_service


def register_email_service(service: EmailService) -> None:
  global _email_service
  _email_service = service
