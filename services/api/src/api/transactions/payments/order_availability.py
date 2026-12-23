"""Whether a company can pay through the bank right now, from which of its accounts, and whether the provider has
verified the company (src/lib/payments/orders/availability.ts, banking.api.14).

Stubs (PLAN 4.10) for GET /payments/availability and the signatory link's verification (banking.api.10)."""

from typing import Any

from api.common.port_stub import PortStub
from api.invoices.service import OperationOutcome
from api.transactions.operation_context import OperationContext

_TS = "src/lib/payments/orders/availability.ts"


async def get_payments_readiness(ctx: OperationContext) -> dict[str, Any]:
  """getPaymentsReadiness: `{available, reason, provider, accounts, signer_known, verification, readiness}`; never
  refuses."""
  raise PortStub(f"{_TS}:getPaymentsReadiness")


async def get_company_payment_verification(ctx: OperationContext, *, refresh: bool = False) -> OperationOutcome:
  """getCompanyPaymentVerification: `{status, valid_until, state, link_expires_at, checked_at}`; `refresh` asks the
  provider even when the stored answer is fresh."""
  raise PortStub(f"{_TS}:getCompanyPaymentVerification")


async def start_company_payment_verification(ctx: OperationContext, *, handoff: bool = False) -> OperationOutcome:
  """startCompanyPaymentVerification: `{url, expires_at, state}`; the URL is the hosted form, answered once."""
  raise PortStub(f"{_TS}:startCompanyPaymentVerification")
