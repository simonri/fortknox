"""Sweeping bank payment order claims whose create never ended (the sweep_stale_payment_order_claims RPC, called by
src/lib/payments/orders/sync.ts, banking.api.17).

Stubs (PLAN 4.10) for platform.tests.10 (tests/pg/payment-orders) and the payment status cron's body in
api.transactions.jobs (banking.api.10): banking ports the RPC with sync.ts.
"""

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.run_budget import RunBudget
from api.transactions.bank_feed_cron import SessionFactory


async def sweep_stale_payment_order_claims(session: AsyncSession, before: datetime) -> dict[str, Any]:
  """The `sweep_stale_payment_order_claims(p_before)` RPC (db_objects: python_service): `{marked_unknown, released}`.
  Refuses a `before` closer than ten minutes back."""
  raise PortStub("function:sweep_stale_payment_order_claims")


async def sync_payment_order_statuses(sessions: SessionFactory, log: Any, budget: RunBudget, sweep_budget: RunBudget) -> dict[str, Any]:
  """syncPaymentOrderStatuses: ask the bank about every payment it holds and move the orders; the PaymentStatusSyncResult
  counts. `sweep_budget` is for the two debit sweeps, which call no bank and may run past the reads' budget."""
  raise PortStub("src/lib/payments/orders/sync.ts:syncPaymentOrderStatuses")
