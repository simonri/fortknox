"""The bank switch campaign's mails (src/lib/bank-feed/switch-notifications.ts, banking.api.12).

Stub (PLAN 4.10) for the reminder cron's body in api.transactions.jobs (banking.api.10)."""

from typing import Any

from api.common.port_stub import PortStub
from api.transactions.bank_feed_cron import SessionFactory


async def run_bank_switch_reminder_cron(sessions: SessionFactory, log: Any, *, started_at: float) -> dict[str, Any]:
  """runBankSwitchReminderCron: where every admitted company stands, then the announcement or the due reminder for each
  pending one, when the mails are switched on; the summary an operator can read. `started_at` (epoch milliseconds) is
  where its time budget counts from."""
  raise PortStub("src/lib/bank-feed/switch-notifications.ts:runBankSwitchReminderCron")
