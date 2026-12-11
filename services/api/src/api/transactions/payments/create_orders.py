"""Creating bank payment orders for supplier invoices (the create_payment_orders RPC, called by
src/lib/payments/orders/prepare.ts, banking.api.15).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/payment-order-settlement): banking ports the RPC with prepare.ts.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def create_payment_orders(session: AsyncSession, company_id: UUID, orders: list[dict[str, Any]], user_id: UUID) -> dict[str, Any]:
  """The `create_payment_orders(p_company_id, p_orders, p_user_id)` RPC (db_objects: python_service): `{ok, orders}`
  with the draft orders and their 'created' events, or `{ok: false, code: 'already_in_payment', details}` when an
  order is open on the invoice or its bank money left unmatched (an executed order without a settlement)."""
  raise PortStub("function:create_payment_orders")
