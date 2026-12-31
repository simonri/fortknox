"""Which outbound-mail implementation this deployment uses; port of src/extensions/general/email/lib/email-provider.ts.

1. FORTKNOX_EMAIL_PROVIDER=resend|smtp wins when set (for a deployment that has both configured).
2. FORTKNOX_RESEND_API_KEY present: Resend. SMTP settings on the side never move that mail.
3. FORTKNOX_SMTP_HOST present: SMTP.
4. Otherwise Resend, whose is_configured() is False, so email-dependent features degrade (PDF download, no send).

The email extension registered its service when it was loaded; it is folded into the platform mailer here, so
`configure_email_service` (api.common.init) registers it and asks whether this installation runs the extension.
"""

from typing import Literal

from api.integrations.catalog import configured_extension_ids
from api.mailer.resend import ResendEmailService
from api.mailer.service import EmailService, register_email_service
from api.mailer.smtp import SmtpEmailService
from api.settings import Environment, settings

type EmailProviderKind = Literal["resend", "smtp"]


def resolve_email_provider() -> EmailProviderKind:
  explicit = settings.EMAIL_PROVIDER.strip().lower()
  if explicit == "resend":
    return "resend"
  if explicit == "smtp":
    return "smtp"
  if settings.RESEND_API_KEY:
    return "resend"
  if settings.SMTP_HOST:
    return "smtp"
  return "resend"


def create_email_service(provider: EmailProviderKind | None = None) -> EmailService:
  return SmtpEmailService() if (provider or resolve_email_provider()) == "smtp" else ResendEmailService()


def configure_email_service() -> None:
  """registerEmailService(createEmailService()). The test environment keeps the no-op service, so no test sends mail by
  accident."""
  if settings.ENV != Environment.testing and "email" in configured_extension_ids():
    register_email_service(create_email_service())
