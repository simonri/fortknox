"""The signing request mail to a signer; port of src/lib/email/send-signing-request.ts."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.logging import Logger
from api.mailer import signing_mail_sender
from api.mailer.service import SendEmailOptions, get_email_service
from api.mailer.signing_request_templates import (
  SIGNING_REQUEST_TEMPLATE,
  SigningRequestEmailData,
  generate_signing_request_email_html,
  generate_signing_request_email_subject,
  generate_signing_request_email_text,
)


async def send_signing_request_mail(
  *,
  session: AsyncSession,
  company_id: UUID | str,
  company_name: str,
  requester: str,
  title: str,
  email: str,
  url: str,
  expires_at: str,
  message: str | None,
  log: Logger,
  reminder: bool = False,
  page_count: int | None = None,
  signer_count: int | None = None,
) -> bool:
  """Mail a signer their link to a signing request (signing/requests.ts); True when it went out (the TS's
  `{ emailSent }`). The sender reads "<company> via <platform>", or the company's brand (WL-13) when its team has
  one (signing_mail_sender). A send failure never raises: the link stays valid and the sender can copy it instead.
  `page_count` is the pages in the document when the caller already holds its bytes; `signer_count` how many are
  asked to sign."""
  email_service = get_email_service()
  if not email_service.is_configured():
    log.warning("email service not configured: signing request mail skipped", template=SIGNING_REQUEST_TEMPLATE)
    return False
  sender = await signing_mail_sender.resolve_signing_mail_identity(session, company_id, company_name)
  data = SigningRequestEmailData(
    company_name=company_name,
    requester=requester,
    title=title,
    signing_url=url,
    expires_at=expires_at,
    message=message,
    reminder=reminder,
    page_count=page_count,
    signer_count=signer_count,
    logo=sender.logo,
    platform_name=sender.platform_name,
  )
  result = await email_service.send_email(
    SendEmailOptions(
      to=email,
      subject=generate_signing_request_email_subject(data),
      html=generate_signing_request_email_html(data),
      text=generate_signing_request_email_text(data),
      from_name=sender.from_name,
      from_address=sender.from_address,
      reply_to=sender.reply_to,
    )
  )
  if result.success:
    # The address is the recipient's, the URL carries the token: neither is logged.
    log.info("signing request mail sent", template=SIGNING_REQUEST_TEMPLATE, messageId=result.message_id)
    return True
  log.error("signing request mail send failed", error=result.error or "unknown", template=SIGNING_REQUEST_TEMPLATE)
  return False
