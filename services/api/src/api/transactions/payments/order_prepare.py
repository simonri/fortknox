"""Preparing bank payment orders for supplier invoices (src/lib/payments/orders/prepare.ts, banking.api.15).

Stub (PLAN 4.10): needed by banking.api.10 (POST /payments/orders)."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub
from api.invoices.service import OperationOutcome
from api.transactions.operation_context import OperationContext


async def prepare_payment_orders(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """preparePaymentOrders over `{supplierInvoiceIds, cashAccountId, executionDate, useStatedPayeeFor, today, dryRun}`."""
  raise PortStub("src/lib/payments/orders/prepare.ts:preparePaymentOrders")
