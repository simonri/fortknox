"""Mailing the people behind a bank payment that ended rejected or failed (src/lib/payments/orders/outcome-notify.ts,
banking.api.15).

Stub (PLAN 4.10) for the payment status cron's body in api.transactions.jobs (banking.api.10)."""

from typing import Any

from api.common.port_stub import PortStub
from api.transactions.bank_feed_cron import SessionFactory


async def notify_failed_payments(sessions: SessionFactory, log: Any) -> dict[str, Any]:
  """notifyFailedPayments: `{considered, mailed, notified, claimRefused, errors}`."""
  raise PortStub("src/lib/payments/orders/outcome-notify.ts:notifyFailedPayments")
