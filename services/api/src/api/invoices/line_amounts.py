"""src/lib/bookkeeping/invoice-line-amounts.ts (ported early by invoicing.api.01): per-line amount math for invoice items with an
optional percentage discount, exact in öre so every surface (editor preview, build-invoice-write, PDF, Peppol BG-27)
agrees:

  gross    = roundOre(quantity * unit_price)
  discount = roundOre(gross * discount_percent / 100)
  net      = roundOre(gross - discount)
  vat      = netVat(net, vat_rate / 100)           (compute_line_vat)

A line with no discount is rounded to öre the same way: the raw product of a three-decimal unit price stored a
line_total and a header total a fraction of an öre off, which no payment could match. The math runs on the doubles the
TS used (round_ore_double), so a stored line_total is the same double.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.bookkeeping.gross_split import net_vat
from api.money import round_ore_double, to_double


@dataclass(frozen=True, slots=True)
class LineAmounts:
  gross: float
  discount: float
  net: float


def _num(value: Any) -> float:
  """`value || 0` on a JS number."""
  if value is None:
    return 0.0
  f = to_double(value)
  return f if f == f and f != 0 else 0.0


def has_line_discount(discount_percent: Any) -> bool:
  """True when the value is a discount that actually changes the line."""
  # A numeric column reads as Decimal here where PostgREST handed the TS a JSON number.
  return isinstance(discount_percent, (int, float, Decimal)) and not isinstance(discount_percent, bool) and discount_percent > 0


def compute_line_amounts(quantity: Any, unit_price: Any, discount_percent: Any = None) -> LineAmounts:
  gross = round_ore_double(_num(quantity) * _num(unit_price))
  if not has_line_discount(discount_percent):
    return LineAmounts(gross=gross, discount=0.0, net=gross)
  discount = round_ore_double((gross * float(discount_percent)) / 100)
  return LineAmounts(gross=gross, discount=discount, net=round_ore_double(gross - discount))


def compute_line_net(quantity: Any, unit_price: Any, discount_percent: Any = None) -> float:
  """The net line total (what invoice_items.line_total stores)."""
  return compute_line_amounts(quantity, unit_price, discount_percent).net


def compute_line_vat(net: Any, vat_rate_percent: Any) -> float:
  """The VAT of one invoice line, what invoice_items.vat_amount stores: net_vat for a rate in percent, the unit invoice
  rows carry. The one per-line VAT rule (crm#1343: 571,30
  kr at 25 % is 142,83, never 142,82)."""
  return net_vat(to_double(net), to_double(vat_rate_percent) / 100)
