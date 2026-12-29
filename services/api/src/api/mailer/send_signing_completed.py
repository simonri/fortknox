"""The signed copy mail; port of src/lib/email/send-signing-completed.ts."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.logging import Logger
from api.mailer import signing_mail_sender
from api.mailer.service import EmailAttachment, SendEmailOptions, get_email_service
from api.mailer.signing_completed_templates import (
  SIGNING_COMPLETED_TEMPLATE,
  SigningCompletedEmailData,
  SigningCompletedSigner,
  generate_signing_completed_email_html,
  generate_signing_completed_email_subject,
  generate_signing_completed_email_text,
)


@dataclass(frozen=True, slots=True)
class SignedPdf:
  filename: str
  bytes: bytes


async def send_signing_completed_mail(
  *,
  session: AsyncSession,
  company_id: UUID | str,
  company_name: str,
  title: str,
  completed_at: str,
  signers: list[SigningCompletedSigner],
  verify_url: str,
  recipients: list[str],
  pdf: SignedPdf,
  log: Logger,
  page_count: int | None = None,
) -> int:
  """Mail the signed copy of a completed signing request (signing/seal.ts) to each address, one mail per recipient
  so no one sees the others' addresses; answers how many went out (the TS's `{ sent }`). The same sender as the
  request mail (signing_mail_sender). A send failure never raises: the copy is in the archive, and a signer with the
  link can still fetch it there. `page_count` is the pages in the original document."""
  if len(recipients) == 0:
    return 0
  email_service = get_email_service()
  if not email_service.is_configured():
    log.warning("email service not configured: signed copy mail skipped", template=SIGNING_COMPLETED_TEMPLATE)
    return 0
  sender = await signing_mail_sender.resolve_signing_mail_identity(session, company_id, company_name)
  data = SigningCompletedEmailData(
    company_name=company_name,
    title=title,
    completed_at=completed_at,
    signers=signers,
    page_count=page_count,
    verify_url=verify_url,
    logo=sender.logo,
    platform_name=sender.platform_name,
  )
  subject = generate_signing_completed_email_subject(data)
  html = generate_signing_completed_email_html(data)
  text = generate_signing_completed_email_text(data)
  content = bytes(pdf.bytes)
  sent = 0
  for to in recipients:
    result = await email_service.send_email(
      SendEmailOptions(
        to=to,
        subject=subject,
        html=html,
        text=text,
        from_name=sender.from_name,
        from_address=sender.from_address,
        reply_to=sender.reply_to,
        attachments=[EmailAttachment(filename=pdf.filename, content=content, content_type="application/pdf")],
      )
    )
    # The address is the recipient's: never logged.
    if result.success:
      sent += 1
    else:
      log.error("signed copy mail send failed", error=result.error or "unknown", template=SIGNING_COMPLETED_TEMPLATE)
  log.info("signed copy mailed", template=SIGNING_COMPLETED_TEMPLATE, sent=sent, recipients=len(recipients))
  return sent
