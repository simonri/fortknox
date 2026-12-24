"""Who may pay through the bank from this installation (port of src/lib/payments/orders/switched-on.ts, ported early by
banking.api.10).

Two questions, asked together at every door that starts something new (availability, the company verification, preparing
orders, starting a signing):

  1. Does the installation serve bank payments at all? A registered payment initiation provider, present when a connector
     key is configured.
  2. Is the company on a paid plan? Bank payments ride CAPABILITY.bank_sync, the paid key of the bank services.

FORTKNOX_OPENPAYMENTS_COMPANY_IDS is the pilot switch (order_pilot). Polling, cancelling and resolving an order that
already exists never ask here: money at the bank must stay followable after a plan lapses (freeze and retain), so those
paths take the provider straight from the registry.
"""

from typing import Any

from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider, order_pilot


async def open_payments_door(ctx: OperationContext) -> dict[str, Any]:
  """openPaymentsDoor: `{ok: True, provider}` for a company that may pay through the bank, or `{ok: False, reason}`
  (no_provider, not_in_pilot, subscription). The sandbox check stays with the callers that need it: a sandbox company is
  refused for a different reason and never gets an upsell."""
  provider = await initiation_provider.get_payment_initiation_provider(ctx.company_id)
  if provider is None:
    return {"ok": False, "reason": "no_provider"}
  admitted = await order_pilot.payments_admitted(ctx.session, ctx.company_id)
  return {"ok": True, "provider": provider} if admitted["ok"] else admitted
