"""Port of src/lib/reminders/__tests__/email-channel.test.ts."""

from dataclasses import replace
from typing import Any

import pytest
from api.invoices.reminders_channel import ReminderChannelError, ReminderMessage, ReminderReceipt
from api.invoices.reminders_email_channel import create_email_reminder_channel
from api.mailer.service import EmailAttachment, EmailFrom, SendEmailOptions, SendEmailResult

pytestmark = pytest.mark.asyncio

MESSAGE = ReminderMessage(
  company_id="company-1",
  to=["kund@example.se"],
  cc=[],
  bcc=[],
  reply_to="faktura@saljaren.se",
  from_name="Säljaren AB",
  subject="Vänlig påminnelse: Faktura F-1042",
  html="<p>Hej</p>",
  text="Hej",
)


class Service:
  def __init__(self, result: SendEmailResult | Exception, *, configured: bool = True) -> None:
    self.result, self.configured, self.sent = result, configured, list[SendEmailOptions]()

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


async def test_hands_the_message_and_the_invoice_pdf_to_the_email_service() -> None:
  service = Service(SendEmailResult(success=True, provider="resend", message_id="msg-1"))
  pdf = EmailAttachment(filename="Faktura F-1042.pdf", content=b"%PDF", content_type="application/pdf")
  own = EmailFrom(name="Säljaren", address="faktura@saljaren.se")
  message = replace(MESSAGE, attachments=[pdf], bcc=["arkiv@saljaren.se"], from_=own, from_address="brand@example.se")
  assert await create_email_reminder_channel(service).send(message) == ReminderReceipt(provider="resend", provider_message_id="msg-1")
  assert service.sent == [
    SendEmailOptions(
      to=["kund@example.se"],
      cc=None,
      bcc=["arkiv@saljaren.se"],
      subject=MESSAGE.subject,
      html="<p>Hej</p>",
      text="Hej",
      reply_to="faktura@saljaren.se",
      from_name="Säljaren AB",
      from_address="brand@example.se",
      from_=own,
      attachments=[pdf],
    )
  ]


async def test_sends_no_attachment_when_there_is_no_pdf() -> None:
  service = Service(SendEmailResult(success=True, provider="smtp"))
  assert await create_email_reminder_channel(service).send(MESSAGE) == ReminderReceipt(provider="smtp", provider_message_id=None)
  assert service.sent[0].attachments == []


async def test_hands_the_idempotency_key_to_the_email_service_when_there_is_one() -> None:
  service = Service(SendEmailResult(success=True, provider="resend", message_id="msg-1"))
  channel = create_email_reminder_channel(service)
  await channel.send(replace(MESSAGE, idempotency_key="reminder-rem-1-1"))
  await channel.send(MESSAGE)
  assert [options.idempotency_key for options in service.sent] == ["reminder-rem-1-1", None]


@pytest.mark.parametrize(
  ("result", "configured", "code", "unknown"),
  [
    (SendEmailResult(success=False, error="rejected", outcome_unknown=False), True, "EMAIL_SEND_FAILED", False),
    # No answer, or a server error after the provider took it (Resend).
    (SendEmailResult(success=False, error="Unable to fetch data", outcome_unknown=True), True, "EMAIL_SEND_FAILED", True),
    # A service that cannot tell (SMTP) is read as unknown: a retry could remind twice.
    (SendEmailResult(success=False, error="connection timeout"), True, "EMAIL_SEND_FAILED", True),
    (RuntimeError("socket hang up"), True, "EMAIL_SEND_THREW", True),
    (SendEmailResult(success=True), False, "EMAIL_NOT_CONFIGURED", False),
  ],
)
async def test_says_whether_a_failure_may_have_gone_out(result: Any, configured: bool, code: str, unknown: bool) -> None:
  with pytest.raises(ReminderChannelError) as caught:
    await create_email_reminder_channel(Service(result, configured=configured)).send(MESSAGE)
  assert (caught.value.code, caught.value.outcome_unknown) == (code, unknown)
