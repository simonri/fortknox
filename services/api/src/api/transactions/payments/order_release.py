"""Letting go of a claimed bank payment order (the release_payment_order RPC, called by
src/lib/payments/orders/release.ts, banking.api.15).

Stub (PLAN 4.10) for platform.tests.10 (tests/pg/payment-orders): banking ports the RPC with release.ts.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def release_payment_order(
  session: AsyncSession,
  company_id: UUID,
  order_id: UUID,
  batch_id: UUID,
  provider_payment_id: str | None,
  provider_status: str | None,
  reason: str,
  error_code: str | None = None,
  user_id: UUID | None = None,
) -> dict[str, Any]:
  """The `release_payment_order(p_company_id, p_order_id, p_batch_id, p_provider_payment_id, p_provider_status,
  p_reason, p_error_code, p_user_id)` RPC (db_objects: python_service): `{ok, status}` (approved, or cancelled when
  the invoice no longer needs paying), or `{ok: false, code}` (moved, create_in_progress)."""
  raise PortStub("function:release_payment_order")
