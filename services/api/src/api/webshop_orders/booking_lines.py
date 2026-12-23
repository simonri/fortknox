"""The prefill lines and description of a webbshop order's verifikat (src/lib/webshop-orders/booking-lines.ts).

Stub (PLAN 4.10): webshops.api.05 ports the file. Needed by platform.tests.10
(tests/integrity/test_pg_posting_parity_blocks.py, the webbshop flows).
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub
from api.invoices.paid_at_issue import DEFAULT_PAYMENT_ACCOUNT


def order_booking_description(order: dict[str, Any]) -> str:
  """orderBookingDescription."""
  raise PortStub("src/lib/webshop-orders/booking-lines.ts:orderBookingDescription")


def build_order_booking_lines(*, order: dict[str, Any]) -> list[dict[str, Any]]:
  """buildOrderBookingLines."""
  raise PortStub("src/lib/webshop-orders/booking-lines.ts:buildOrderBookingLines")


def resolve_payment_account(order: Mapping[str, Any], settings: Mapping[str, Any] | None) -> dict[str, Any]:
  """resolvePaymentAccount: {account, invoiceMode, mapped} for the order's payment method under its store's mapping. The
  TS body, not a raising stub: GET /invoices/paid-at-issue-accounts asks it for every draft made from an order
  (invoicing.delta.05)."""
  method = order.get("payment_method")
  policy = ((settings or {}).get("payment_method_account_map") or {}).get(method) if method else None
  if not policy:
    return {"account": DEFAULT_PAYMENT_ACCOUNT, "invoiceMode": False, "mapped": False}
  if policy.get("mode") == "invoice":
    return {"account": DEFAULT_PAYMENT_ACCOUNT, "invoiceMode": True, "mapped": True}
  return {"account": policy["account"], "invoiceMode": False, "mapped": True}
