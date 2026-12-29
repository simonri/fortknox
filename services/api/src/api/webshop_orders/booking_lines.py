"""The prefill lines of a webshop order's verifikat (src/lib/webshop-orders/booking-lines.ts).

Ported so far (webshops.api.01): the accounts the prefill can emit, default_entry_date and fallback_vat_breakdown;
resolve_payment_account by invoicing.delta.05. order_booking_description and build_order_booking_lines are stubs (PLAN
4.10) until webshops.api.05, needed by platform.tests.10 (tests/integrity/test_pg_posting_parity_blocks.py).
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from api.common.port_stub import PortStub
from api.invoices.paid_at_issue import DEFAULT_PAYMENT_ACCOUNT
from api.money import Number, round_ore, to_double

# Default revenue account per Swedish VAT rate: the BAS 2026 "Försäljning inom Sverige" accounts.
DEFAULT_REVENUE_ACCOUNT_BY_RATE: Mapping[int, str] = MappingProxyType({25: "3001", 12: "3002", 6: "3003", 0: "3004"})

# Output VAT account per rate.
VAT_ACCOUNT_BY_RATE: Mapping[int, str] = MappingProxyType({25: "2611", 12: "2621", 6: "2631"})

# Öresavrundning. A residual above öre scale on it means the order's totals do not match its VAT breakdown.
ROUNDING_ACCOUNT = "3740"

# Every account the prefill can emit, as a closed set. seed_chart_of_accounts() seeds a minimal chart: 3004, 3740 and the
# clearing account are not in it, and the engine refuses an account that is missing or inactive. Callers pass this set to
# ensure_webshop_prefill_accounts, so the accounts our own prefill needs are added on first use, and only ever these.
WEBSHOP_PREFILL_ACCOUNTS: tuple[str, ...] = (
  DEFAULT_PAYMENT_ACCOUNT,
  *DEFAULT_REVENUE_ACCOUNT_BY_RATE.values(),
  *VAT_ACCOUNT_BY_RATE.values(),
  ROUNDING_ACCOUNT,
)


def default_entry_date(order: Mapping[str, Any]) -> str:
  """defaultEntryDate: the day an order's sale is booked on, the day it was paid, else the day it was placed. Bokför's
  default verifikat date and the date of a kontantfaktura made from the order (crm#2322), so both book the sale on the
  same day."""
  return str(order["order_date"] if order["paid_date"] is None else order["paid_date"])[:10]


def fallback_vat_breakdown(total: Number, total_tax: Number) -> list[dict[str, Any]]:
  """fallbackVatBreakdown: when the sync could not build a per-rate breakdown, one bucket whose rate is inferred from the
  tax/net ratio; an unknown mix is presented as a 25% bucket for the user to correct."""
  gross, tax = round_ore(abs(total)), round_ore(abs(total_tax))
  net = round_ore(abs(total) - abs(total_tax))
  if net <= 0:
    return [{"rate": 0, "net": gross, "tax": round_ore(0)}]
  if tax == 0:
    return [{"rate": 0, "net": net, "tax": round_ore(0)}]
  ratio = to_double(tax) / to_double(net)
  rate = next((rate for rate in (25, 12, 6) if abs(ratio - rate / 100) < 0.005), 25)
  return [{"rate": rate, "net": net, "tax": tax}]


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
