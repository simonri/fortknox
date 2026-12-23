"""The registry of payment initiation providers (src/lib/payments/initiation/provider.ts, banking.api.14).

Stub (PLAN 4.10): needed by banking.api.10 (order_switched_on)."""

from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def get_payment_initiation_provider(company_id: UUID) -> Any | None:
  """getPaymentInitiationProvider: the provider that serves the company, or None when none is registered."""
  raise PortStub("src/lib/payments/initiation/provider.ts:getPaymentInitiationProvider")
