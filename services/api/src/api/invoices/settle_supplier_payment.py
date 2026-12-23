"""Settling a supplier invoice with a payment, the one path the mark-paid doors take
(src/lib/invoices/settle-supplier-payment.ts).

Stubs (PLAN 4.10), needed by purchasing.delta.02's mark-paid cases and purchasing.delta.03's mark-paid route;
invoicing.api.27 ports them. The plan is the TS SupplierSettlementPlan, the input its SupplierSettlementInput with
snake_case keys.
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def plan_supplier_settlement(ctx: OperationContext, invoice: Mapping[str, Any], input_: Mapping[str, Any]) -> OperationOutcome:
  """Every check of a payment of `invoice` (its row with supplier and items), writing nothing: the plan in `data`, or the
  refusal."""
  raise PortStub("src/lib/invoices/settle-supplier-payment.ts:planSupplierSettlement")


async def book_supplier_settlement(ctx: OperationContext, plan: Mapping[str, Any], actor: Mapping[str, Any]) -> OperationOutcome:
  """Book a plan: the registration first when it is required, then the payment verifikat, its row and the status."""
  raise PortStub("src/lib/invoices/settle-supplier-payment.ts:bookSupplierSettlement")
