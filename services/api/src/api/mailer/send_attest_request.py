"""The Godkänn / Neka mail to an attester; port of src/lib/email/send-attest-request.ts."""

import dataclasses
from uuid import UUID

from api.logging import Logger
from api.mailer import brand_sender
from api.mailer.attest_request_templates import (
  ATTEST_REQUEST_TEMPLATE,
  AttestRequestEmailData,
  generate_attest_request_email_html,
  generate_attest_request_email_subject,
  generate_attest_request_email_text,
)
from api.mailer.service import SendEmailOptions, get_email_service


async def send_attest_request_mail(*, company_id: UUID | str, email: str, data: AttestRequestEmailData, log: Logger) -> bool:
  """Mail an attester the Godkänn / Neka links for a supplier invoice (attest-notify.ts); True when it went out (the
  TS's `{ emailSent }`). Brand mail (WL-13): the sender follows the brand of the company, and `data.app_name` is
  replaced by it. A send failure never raises: the worklist row still asks for the attest."""
  email_service = get_email_service()
  if not email_service.is_configured():
    log.warning("email service not configured: attest request mail skipped", template=ATTEST_REQUEST_TEMPLATE)
    return False
  sender = await brand_sender.get_sender_for_company(company_id)
  branded = dataclasses.replace(data, app_name=sender.brand.app_name if sender.brand is not None else None)
  result = await email_service.send_email(
    SendEmailOptions(
      to=email,
      subject=generate_attest_request_email_subject(branded),
      html=generate_attest_request_email_html(branded),
      text=generate_attest_request_email_text(branded),
      from_name=sender.from_name,
      from_address=sender.from_address,
      reply_to=sender.reply_to,
    )
  )
  if result.success:
    # The address is the recipient's, the URLs carry the token: neither is logged.
    log.info("attest request mail sent", template=ATTEST_REQUEST_TEMPLATE, messageId=result.message_id)
    return True
  log.error("attest request mail send failed", error=result.error or "unknown", template=ATTEST_REQUEST_TEMPLATE)
  return False
