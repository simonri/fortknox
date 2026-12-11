"""A person resolving a bank payment order whose outcome the app cannot learn (the resolve_payment_order RPC, called
by src/lib/payments/orders/lifecycle.ts, banking.api.15).

Stub (PLAN 4.10) for platform.tests.10 (tests/pg/payment-orders): banking ports the RPC with lifecycle.ts.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def resolve_payment_order(
  session: AsyncSession,
  company_id: UUID,
  order_id: UUID,
  resolution: str,
  user_id: UUID,
  bank_answer: str | None = None,
  supplier_invoice_payment_id: UUID | None = None,
) -> dict[str, Any]:
  """The `resolve_payment_order(p_company_id, p_order_id, p_resolution, p_user_id, p_bank_answer,
  p_supplier_invoice_payment_id)` RPC (db_objects: python_service): `{ok, status}` (cancelled for not_at_bank, executed
  for paid), or `{ok: false, code}` (not_resolvable, payment_not_found, payment_mismatch)."""
  raise PortStub("function:resolve_payment_order")
