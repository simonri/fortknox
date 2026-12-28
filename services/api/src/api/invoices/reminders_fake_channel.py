"""A reminder channel that keeps what it was given instead of sending it (src/lib/reminders/channels/fake.ts): tests, and the
sandbox, where no reminder may reach a real address."""

from typing import Literal

from api.invoices.reminders_channel import ReminderMessage, ReminderReceipt


class FakeReminderChannel:
  kind: Literal["email"] = "email"

  def __init__(self) -> None:
    self.sent: list[ReminderMessage] = []
    # Makes the next sends raise it.
    self.failure: Exception | None = None

  async def send(self, message: ReminderMessage) -> ReminderReceipt:
    if self.failure is not None:
      raise self.failure
    self.sent.append(message)
    return ReminderReceipt(provider="fake", provider_message_id=f"fake-{len(self.sent)}")
