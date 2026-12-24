"""The daily reminder batch (src/lib/reminders/gather.ts, invoicing.api.28).

Stub (PLAN 4.10), needed by the invoices.reminders_batch job (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from typing import Any

from api.common.port_stub import PortStub


async def run_reminder_batch_cron(*, log: Any, deadline_ms: int) -> dict[str, Any]:
  """runReminderBatchCron: withdraw stale batches, send the automatic reminders whose bank check passed and stage the rest for
  approval; answers {enabled, companies, staged, empty, ...}. Starts no company and no automatic reminder after
  `deadline_ms`. Opens its own sessions, one per company."""
  raise PortStub("src/lib/reminders/gather.ts:runReminderBatchCron")
