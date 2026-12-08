"""The payment signing link mail; port of src/lib/email/send-payment-signing-request.ts."""

from decimal import Decimal
from uuid import UUID

from api.logging import Logger
from api.mailer import brand_sender
from api.mailer.payment_signing_request_templates import (
  PAYMENT_SIGNING_REQUEST_TEMPLATE,
  PaymentSigningRequestEmailData,
  generate_payment_signing_request_email_html,
  generate_payment_signing_request_email_subject,
  generate_payment_signing_request_email_text,
)
from api.mailer.service import SendEmailOptions, get_email_service


async def send_payment_signing_request_mail(
  *,
  company_id: UUID | str,
  company_name: str,
  requester: str,
  order_count: int,
  total_amount: Decimal,
  currency: str,
  email: str,
  url: str,
  expires_at: str,
  note: str | None,
  log: Logger,
) -> bool:
  """Mail a payment signing link (payments/orders/signing-links.ts) to the firmatecknare; True when it went out (the
  TS's `{ emailSent }`). Brand mail (WL-13): the sender identity follows the brand of the company the payments leave
  from, as for the signatory link of a bank consent. A send failure never raises: the link stays valid and the caller
  shows it for copying."""
  sender = await brand_sender.get_sender_for_company(company_id)
  email_service = get_email_service()
  if not email_service.is_configured():
    log.warning("email service not configured: payment signing link mail skipped", template=PAYMENT_SIGNING_REQUEST_TEMPLATE)
    return False
  data = PaymentSigningRequestEmailData(
    company_name=company_name,
    requester=requester,
    order_count=order_count,
    total_amount=total_amount,
    currency=currency,
    signing_url=url,
    expires_at=expires_at,
    note=note,
    app_name=sender.brand.app_name if sender.brand is not None else None,
  )
  result = await email_service.send_email(
    SendEmailOptions(
      to=email,
      subject=generate_payment_signing_request_email_subject(data),
      html=generate_payment_signing_request_email_html(data),
      text=generate_payment_signing_request_email_text(data),
      from_name=sender.from_name,
      from_address=sender.from_address,
      reply_to=sender.reply_to,
    )
  )
  if result.success:
    # The address is the recipient's, the URL carries the token: neither is logged.
    log.info("payment signing link mail sent", template=PAYMENT_SIGNING_REQUEST_TEMPLATE, messageId=result.message_id)
    return True
  log.error("payment signing link mail send failed", error=result.error or "unknown", template=PAYMENT_SIGNING_REQUEST_TEMPLATE)
  return False
