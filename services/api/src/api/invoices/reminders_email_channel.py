"""Reminders by email (src/lib/reminders/channels/email.ts), over whichever EmailService the installation registered.

A failure the service reports as a refusal (outcome_unknown False) left nothing behind. Anything else may have gone out, so
it is marked outcome unknown: a send that raised, a failure the service says may have been sent (no answer, a server error
after the provider took it), and one from a service that cannot tell (SMTP says nothing either way)."""

from typing import Literal

from api.invoices.reminders_channel import ReminderChannel, ReminderChannelError, ReminderMessage, ReminderReceipt
from api.mailer.service import EmailService, SendEmailOptions


class _EmailReminderChannel:
  kind: Literal["email"] = "email"

  def __init__(self, service: EmailService) -> None:
    self._service = service

  async def send(self, message: ReminderMessage) -> ReminderReceipt:
    if not self._service.is_configured():
      raise ReminderChannelError("EMAIL_NOT_CONFIGURED", outcome_unknown=False)
    options = SendEmailOptions(
      to=message.to,
      cc=message.cc or None,
      bcc=message.bcc or None,
      subject=message.subject,
      html=message.html,
      text=message.text,
      reply_to=message.reply_to,
      from_name=message.from_name,
      from_address=message.from_address or None,
      # The company's own verified sender wins over the brand address.
      from_=message.from_,
      attachments=list(message.attachments),
      idempotency_key=message.idempotency_key or None,
    )
    try:
      result = await self._service.send_email(options)
    except Exception as error:
      raise ReminderChannelError("EMAIL_SEND_THREW", outcome_unknown=True) from error
    if not result.success:
      raise ReminderChannelError("EMAIL_SEND_FAILED", outcome_unknown=result.outcome_unknown is not False, detail=result.error)
    return ReminderReceipt(provider="unknown" if result.provider is None else result.provider, provider_message_id=result.message_id)


def create_email_reminder_channel(service: EmailService) -> ReminderChannel:
  """createEmailReminderChannel."""
  return _EmailReminderChannel(service)
