"""SMTP email service (PLAN 4.6: api/mailer sends over SMTP with aiosmtplib; Mailpit in the local stack).

Port of the sending half of Accounted's src/extensions/general/email/lib/smtp-service.ts (nodemailer there):

- The From header is built as Accounted built it for both providers (`build_smtp_from_header`): the company's own
  verified sender as "<name> <address>", a verified brand address, else the platform address with the caller's
  display name or the app name, with the same header-injection defence and RFC 5322 display-name quoting.
- STARTTLS is required unless the operator opts out for a plaintext LAN relay (nodemailer's default is
  opportunistic, which lets an on-path attacker strip it and read the credentials and every invoice PDF).
- A relay that refuses to send as the company's address (e.g. a Microsoft 365 "send as" policy) rejected the
  message, so nothing went out: the send is retried once as the platform sender.

Settings: FORTKNOX_SMTP_HOST/PORT/USERNAME/PASSWORD, SMTP_USE_TLS (Accounted's SMTP_SECURE), SMTP_REQUIRE_TLS,
SMTP_TLS_REJECT_UNAUTHORIZED and MAIL_FROM ("Name <address>": its address is Accounted's SMTP_FROM_EMAIL, its name the
platform app name that getBranding().appName supplied). The provider choice (Resend or SMTP, EMAIL_PROVIDER) and the
Resend adapter are the channels module's (email extension); `configure_email_service` registers SMTP whenever it is
configured.
"""

import base64
import re
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

import aiosmtplib
import structlog

from api.logging import Logger
from api.mailer.service import SendEmailOptions, SendEmailResult, register_email_service
from api.settings import Environment, settings

log: Logger = structlog.get_logger("email-smtp")

_HEADER_UNSAFE = re.compile(r"[\r\n<>]")
# RFC 5322 "specials" that make a bare display name ambiguous.
_DISPLAY_NAME_SPECIALS = re.compile(r'[()<>\[\]:;@\\,."]')
# A last-line guard against a malformed company_sending_domains row, not an RFC 5322 parser.
_FROM_ADDRESS_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}@[a-z0-9.-]{4,253}$")


def _sanitize_header_part(s: str) -> str:
  return _HEADER_UNSAFE.sub("", s).strip()


def _encode_display_name(name: str) -> str:
  """Quote a display name only when RFC 5322 requires it; escape `\\` and `"`."""
  if not _DISPLAY_NAME_SPECIALS.search(name):
    return name
  escaped = re.sub(r'[\\"]', lambda m: "\\" + m.group(0), name)
  return f'"{escaped}"'


def build_smtp_from_header(
  *, default_from_email: str, app_name: str, from_name: str | None = None, from_: tuple[str, str] | None = None, from_address: str | None = None
) -> str:
  """smtp-service.ts buildSmtpFromHeader. `from_` is (name, address) of the company's verified sending domain;
  `from_address` is only ever set by api.mailer.brand_sender for verified brand sender domains. A name without an
  explicit address shows the name alone over the platform address. A malformed explicit sender falls through to the
  platform default rather than failing the send."""
  safe_app_name = _sanitize_header_part(app_name)
  if from_ is not None:
    address = from_[1].strip().lower()
    name = _sanitize_header_part(from_[0])
    if _FROM_ADDRESS_PATTERN.match(address) and name:
      return f"{_encode_display_name(name)} <{address}>"
  safe_from_name = _sanitize_header_part(from_name) if from_name else None
  safe_from_address = _sanitize_header_part(from_address) if from_address else None
  if safe_from_address:
    return f"{_encode_display_name(safe_from_name)} <{safe_from_address}>" if safe_from_name else safe_from_address
  if safe_from_name:
    return f"{_encode_display_name(safe_from_name)} <{default_from_email}>"
  return f"{_encode_display_name(safe_app_name)} <{default_from_email}>"


@dataclass(frozen=True, slots=True)
class SmtpSettings:
  host: str
  port: int
  secure: bool
  user: str | None
  password: str | None
  from_email: str
  app_name: str
  reject_unauthorized: bool
  require_tls: bool


def read_smtp_settings() -> SmtpSettings | None:
  """The SMTP settings, or None when the minimum (host and a From address) is missing."""
  host = settings.SMTP_HOST.strip()
  app_name, from_email = parseaddr(settings.MAIL_FROM)
  if not host or "@" not in from_email:
    return None
  require_tls = settings.SMTP_REQUIRE_TLS
  if require_tls is None:
    require_tls = settings.ENV not in (Environment.development, Environment.testing)
  return SmtpSettings(
    host=host,
    port=settings.SMTP_PORT if settings.SMTP_PORT > 0 else (465 if settings.SMTP_USE_TLS else 587),
    secure=settings.SMTP_USE_TLS,
    user=settings.SMTP_USERNAME.strip() or None,
    password=settings.SMTP_PASSWORD or None,
    from_email=from_email,
    app_name=app_name or "Fortknox",
    reject_unauthorized=settings.SMTP_TLS_REJECT_UNAUTHORIZED,
    require_tls=require_tls,
  )


def _address_list(addresses: str | list[str] | None) -> list[str]:
  if not addresses:
    return []
  return [addresses] if isinstance(addresses, str) else list(addresses)


def build_message(options: SendEmailOptions, from_header: str) -> EmailMessage:
  """The MIME message: text and html alternatives (html alone when there is no text), attachments (a str content is
  base64, as Accounted's Buffer.from(content, 'base64')), Bcc kept out of the headers."""
  message = EmailMessage()
  message["From"] = from_header
  message["To"] = ", ".join(_address_list(options.to))
  if cc := _address_list(options.cc):
    message["Cc"] = ", ".join(cc)
  if options.reply_to:
    message["Reply-To"] = options.reply_to
  message["Subject"] = options.subject
  message["Message-ID"] = make_msgid(domain=parseaddr(from_header)[1].rpartition("@")[2] or None)
  if options.text is not None:
    message.set_content(options.text)
    message.add_alternative(options.html, subtype="html")
  else:
    message.set_content(options.html, subtype="html")
  for attachment in options.attachments:
    content = base64.b64decode(attachment.content) if isinstance(attachment.content, str) else bytes(attachment.content)
    maintype, _, subtype = (attachment.content_type or "application/octet-stream").partition("/")
    message.add_attachment(content, maintype=maintype, subtype=subtype or "octet-stream", filename=attachment.filename)
  return message


class SmtpEmailService:
  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    smtp = read_smtp_settings()
    if smtp is None:
      return SendEmailResult(success=False, error="Email service is not configured")

    from_ = (options.from_.name, options.from_.address) if options.from_ else None
    from_header = build_smtp_from_header(
      default_from_email=smtp.from_email, app_name=smtp.app_name, from_name=options.from_name, from_=from_, from_address=options.from_address
    )
    # The retry drops both the company sender and the brand address, so it differs from `from_header` whenever
    # either was set.
    platform_from = build_smtp_from_header(default_from_email=smtp.from_email, app_name=smtp.app_name, from_name=options.from_name)
    recipients = _address_list(options.to) + _address_list(options.cc) + _address_list(options.bcc)

    async def send(header: str) -> str:
      message = build_message(options, header)
      await aiosmtplib.send(
        message,
        recipients=recipients,
        hostname=smtp.host,
        port=smtp.port,
        username=smtp.user,
        password=(smtp.password or "") if smtp.user else None,
        use_tls=smtp.secure,
        # Implicit TLS needs no upgrade; otherwise STARTTLS is required unless opted out (then opportunistic).
        start_tls=False if smtp.secure else (True if smtp.require_tls else None),
        validate_certs=smtp.reject_unauthorized,
      )
      return str(message["Message-ID"])

    try:
      try:
        message_id = await send(from_header)
      except Exception as error:
        if from_header == platform_from:
          raise
        log.warning("SMTP relay rejected the company sender, retrying as the platform sender", from_=from_header, error=str(error))
        message_id = await send(platform_from)
      return SendEmailResult(success=True, provider="smtp", message_id=message_id)
    except Exception as error:
      log.exception("Failed to send email over SMTP")
      return SendEmailResult(success=False, provider="smtp", error=str(error) or "Unknown error")

  def is_configured(self) -> bool:
    return read_smtp_settings() is not None


def configure_email_service() -> None:
  """Register the SMTP service when SMTP is configured (Accounted's createEmailService for EMAIL_PROVIDER=smtp). The
  test environment keeps the no-op service, so no test sends mail by accident."""
  if settings.ENV != Environment.testing and read_smtp_settings() is not None:
    register_email_service(SmtpEmailService())
