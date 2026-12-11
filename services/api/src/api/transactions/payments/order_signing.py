"""Claiming approved bank payment orders into one signing, and starting a signing again (the
claim_payment_orders_for_signing and rebatch_payment_orders_for_signing RPCs, called by src/lib/payments/orders/signing.ts,
banking.api.16).

Stub (PLAN 4.10) for platform.tests.10 (tests/pg/payment-orders): banking ports the RPCs with signing.ts.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def claim_payment_orders_for_signing(
  session: AsyncSession, company_id: UUID, order_ids: list[UUID], provider: str, user_id: UUID | None = None
) -> dict[str, Any]:
  """The `claim_payment_orders_for_signing(p_company_id, p_order_ids, p_provider, p_user_id)` RPC (db_objects:
  python_service): `{ok, batch, orders}` with the orders moved to submitted under one signing (a basket for several, the
  payment itself for one), or `{ok: false, code}` (not_found, not_approved, mixed_accounts, mixed_currency, ineligible)."""
  raise PortStub("function:claim_payment_orders_for_signing")


async def rebatch_payment_orders_for_signing(session: AsyncSession, company_id: UUID, batch_id: UUID, user_id: UUID | None = None) -> dict[str, Any]:
  """The `rebatch_payment_orders_for_signing(p_company_id, p_batch_id, p_user_id)` RPC (db_objects: python_service):
  `{ok, same, batch, orders}` (the same signing again, or the payments still waiting moved to a new one), or
  `{ok: false, code, details}` (ineligible, not_active, create_in_progress, nothing_to_sign)."""
  raise PortStub("function:rebatch_payment_orders_for_signing")
