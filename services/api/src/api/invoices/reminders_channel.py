"""The reminder channel port (src/lib/reminders/channel.ts): how a reminder reaches the customer.

There is one channel, email, over the installation's EmailService, so no reminder code knows the mail provider: a new
provider is a new EmailService plus a delivery-report parser (api.mailer.delivery_reports). Kivra or post would be further
channels of this same shape. A deterministic fake stands in for tests and the sandbox (reminders_fake_channel)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from api.mailer.service import EmailAttachment, EmailFrom


@dataclass(frozen=True, slots=True)
class ReminderMessage:
  company_id: str
  to: list[str]
  cc: list[str]
  bcc: list[str]
  # Display name on the platform sender.
  from_name: str
  subject: str
  html: str
  text: str
  # Where the customer's answer goes (resolve_invoice_reply_to); none means no "reply to this mail" line.
  reply_to: str | None = None
  # The brand's verified address (get_sender_for_company); the platform address when absent.
  from_address: str | None = None
  # The company's own verified sender (resolve_invoice_sender); platform sender when absent.
  from_: EmailFrom | None = None
  # The invoice PDF as the customer was first emailed it, when there is one.
  attachments: Sequence[EmailAttachment] = ()
  # One per send attempt (reminders_dispatch): a provider that supports it never sends the same attempt twice.
  idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class ReminderReceipt:
  # Who took the message ('resend', 'smtp', 'fake'): with the id it finds the reminder again on a delivery report.
  provider: str
  provider_message_id: str | None


class ReminderChannel(Protocol):
  @property
  def kind(self) -> Literal["email"]: ...

  async def send(self, message: ReminderMessage) -> ReminderReceipt:
    """Returns once the provider took the message; raises ReminderChannelError when it did not."""
    ...


class ReminderChannelError(Exception):
  """`outcome_unknown`: the provider may have sent it anyway (a timeout, a dropped connection, a server error after it took the
  mail). The reminder is recorded as failed either way. A known refusal is tried again at the next decision; an unknown outcome
  stops the ladder for a person to look, since sending it again could remind the customer twice."""

  def __init__(self, code: str, *, outcome_unknown: bool, detail: str | None = None) -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.outcome_unknown = outcome_unknown
