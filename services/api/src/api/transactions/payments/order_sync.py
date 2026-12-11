"""Sweeping bank payment order claims whose create never ended (the sweep_stale_payment_order_claims RPC, called by
src/lib/payments/orders/sync.ts, banking.api.17).

Stub (PLAN 4.10) for platform.tests.10 (tests/pg/payment-orders): banking ports the RPC with sync.ts.
"""

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def sweep_stale_payment_order_claims(session: AsyncSession, before: datetime) -> dict[str, Any]:
  """The `sweep_stale_payment_order_claims(p_before)` RPC (db_objects: python_service): `{marked_unknown, released}`.
  Refuses a `before` closer than ten minutes back."""
  raise PortStub("function:sweep_stale_payment_order_claims")
