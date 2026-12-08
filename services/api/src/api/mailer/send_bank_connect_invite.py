"""The signatory link mail for a bank consent; port of src/lib/email/send-bank-connect-invite.ts."""

from uuid import UUID

from api.logging import Logger
from api.mailer import brand_sender
from api.mailer.bank_connect_invite_templates import (
  BANK_CONNECT_INVITE_TEMPLATE,
  BankConnectInviteEmailData,
  generate_bank_connect_invite_email_html,
  generate_bank_connect_invite_email_subject,
  generate_bank_connect_invite_email_text,
)
from api.mailer.service import SendEmailOptions, get_email_service


async def send_bank_connect_invite_mail(
  *, company_id: UUID | str, company_name: str, requester: str, bank_name: str | None, email: str, url: str, offer_payments: bool, log: Logger
) -> bool:
  """Mail a signatory link (bank-feed invites) to the firmatecknare; True when it went out (the TS's `{ emailSent }`).
  Brand mail (WL-13): the sender identity follows the brand of the company the link concerns, as for the company
  invite. A send failure never raises: the link stays valid and the caller shows it for copying."""
  sender = await brand_sender.get_sender_for_company(company_id)
  email_service = get_email_service()
  if not email_service.is_configured():
    log.warning("email service not configured: signatory link mail skipped", template=BANK_CONNECT_INVITE_TEMPLATE)
    return False
  data = BankConnectInviteEmailData(
    company_name=company_name,
    requester=requester,
    bank_name=bank_name,
    invite_url=url,
    offer_payments=offer_payments,
    app_name=sender.brand.app_name if sender.brand is not None else None,
  )
  result = await email_service.send_email(
    SendEmailOptions(
      to=email,
      subject=generate_bank_connect_invite_email_subject(data),
      html=generate_bank_connect_invite_email_html(data),
      text=generate_bank_connect_invite_email_text(data),
      from_name=sender.from_name,
      from_address=sender.from_address,
      reply_to=sender.reply_to,
    )
  )
  if result.success:
    # The address is the recipient's, the URL carries the token: neither is logged.
    log.info("signatory link mail sent", template=BANK_CONNECT_INVITE_TEMPLATE, messageId=result.message_id)
    return True
  log.error("signatory link mail send failed", error=result.error or "unknown", template=BANK_CONNECT_INVITE_TEMPLATE)
  return False
