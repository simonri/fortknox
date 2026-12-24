"""The reminder channel over the platform mailer (src/lib/reminders/channels/email.ts, invoicing.api.27).

Stub (PLAN 4.10), needed by a reminders route (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from typing import Any

from api.common.port_stub import PortStub
from api.mailer.service import EmailService


def create_email_reminder_channel(service: EmailService) -> Any:
  """createEmailReminderChannel."""
  raise PortStub("src/lib/reminders/channels/email.ts:createEmailReminderChannel")
