"""The nightly refresh of the companies' payments verification (src/lib/payments/orders/verification-sweep.ts,
banking.api.17).

Stub (PLAN 4.10) for the payment status cron's body in api.transactions.jobs (banking.api.10)."""

from datetime import datetime
from typing import Any

from api.common.port_stub import PortStub
from api.common.run_budget import RunBudget
from api.transactions.bank_feed_cron import SessionFactory


async def sweep_payment_verifications(sessions: SessionFactory, log: Any, now: datetime, budget: RunBudget) -> dict[str, Any]:
  """sweepPaymentVerifications: `{considered, refreshed, renewalDue, skipped: {doorClosed, noOrgNumber}, deferred,
  errors, noProvider?}`."""
  raise PortStub("src/lib/payments/orders/verification-sweep.ts:sweepPaymentVerifications")
