"""Claiming approved bank payment orders into one signing, and starting a signing again (the
claim_payment_orders_for_signing and rebatch_payment_orders_for_signing RPCs, called by src/lib/payments/orders/signing.ts,
banking.api.16).

Stub (PLAN 4.10) for platform.tests.10 (tests/pg/payment-orders): banking ports the RPCs with signing.ts.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.invoices.service import OperationOutcome
from api.transactions.operation_context import OperationContext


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


_TS = "src/lib/payments/orders/signing.ts"


async def start_payment_signing(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """startPaymentSigning over `{orderIds, method, signer, returnOrigin, returnPath}`: the signing's view (`{batch_id,
  status, challenge, failure_code, step, orders}`). Stub for banking.api.10."""
  raise PortStub(f"{_TS}:startPaymentSigning")


async def start_second_signature(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """startSecondSignature over `{batchId, method, signer, returnOrigin, returnPath}`. Stub for banking.api.10."""
  raise PortStub(f"{_TS}:startSecondSignature")


async def poll_payment_signing(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """pollPaymentSigning over `{batchId, signer}`. Stub for banking.api.10."""
  raise PortStub(f"{_TS}:pollPaymentSigning")


async def restart_payment_signing(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """restartPaymentSigning over `{batchId, method, signer, returnOrigin, returnPath}`. Stub for banking.api.10."""
  raise PortStub(f"{_TS}:restartPaymentSigning")
