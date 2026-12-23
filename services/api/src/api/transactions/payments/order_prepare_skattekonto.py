"""Preparing a bank payment in to the skattekonto (src/lib/payments/orders/prepare-skattekonto.ts, banking.api.15).

Stub (PLAN 4.10): needed by banking.api.10 (POST /payments/orders/skattekonto)."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub
from api.invoices.service import OperationOutcome
from api.transactions.operation_context import OperationContext


async def prepare_skattekonto_payment_order(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """prepareSkattekontoPaymentOrder over `{cashAccountId, amount, executionDate, source, today, dryRun}`; `source` is what
  order_skattekonto_sources.to_skattekonto_source answers."""
  raise PortStub("src/lib/payments/orders/prepare-skattekonto.ts:prepareSkattekontoPaymentOrder")
