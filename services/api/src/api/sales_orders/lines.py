"""src/lib/sales-orders/lines.ts (ported early by invoicing.api.01): order-line normalisation + totals.

Same line math as invoices (computeLineNet, öre-exact) and the same per-customer VAT gating, so an order that saves here
always converts into an invoice buildInvoiceWriteData accepts. Order totals are informational (the order never books).
Doubles, as the TS computed them (round_ore_double).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from api.invoices.line_amounts import compute_line_net, compute_line_vat
from api.invoices.vat_rules import get_permitted_vat_rates, get_vat_rules
from api.money import round_ore_double, to_double


@dataclass(slots=True)
class NormalizeLinesResult:
  ok: bool
  rows: list[dict[str, Any]] = field(default_factory=list)
  totals: dict[str, float] = field(default_factory=dict)
  code: str | None = None
  details: dict[str, Any] | None = None


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def normalize_sales_order_lines(items: Sequence[Mapping[str, Any]], customer: Mapping[str, Any]) -> NormalizeLinesResult:
  validated = customer.get("vat_number_validated") or False
  country = customer.get("country")
  vat_rules = get_vat_rules(customer["customer_type"], validated, country)
  allowed = list(dict.fromkeys(r.rate for r in get_permitted_vat_rates(customer["customer_type"], validated, country)))

  rows: list[dict[str, Any]] = []
  subtotal = 0.0
  vat = 0.0
  for index, item in enumerate(items):
    if item.get("line_type") == "text":
      rows.append(
        {
          "id": item.get("id"),
          "sort_order": index,
          "line_type": "text",
          "description": item.get("description"),
          "quantity": 0,
          "unit": "",
          "unit_price": 0,
          "discount_percent": 0,
          "vat_rate": 0,
          "line_total": 0,
          "article_id": None,
          "revenue_account": None,
          "dimensions": {},
        }
      )
      continue
    rate = _num(item["vat_rate"]) if item.get("vat_rate") is not None else vat_rules.rate
    if rate not in allowed:
      # Same envelope the invoice builder answers for a rate the customer type does not permit.
      return NormalizeLinesResult(
        ok=False,
        code="INVOICE_CREATE_VAT_RULE_VIOLATION",
        details={"attemptedRate": rate, "allowedRates": allowed, "customerType": customer["customer_type"], "line": index},
      )
    discount = item.get("discount_percent") if item.get("discount_percent") is not None else 0
    line_total = compute_line_net(item.get("quantity"), item.get("unit_price"), discount)
    line_vat = compute_line_vat(line_total, rate)
    subtotal = round_ore_double(subtotal + line_total)
    vat = round_ore_double(vat + line_vat)
    rows.append(
      {
        "id": item.get("id"),
        "sort_order": index,
        "line_type": "product",
        "description": item.get("description"),
        "quantity": item.get("quantity"),
        "unit": item.get("unit"),
        "unit_price": item.get("unit_price"),
        "discount_percent": discount,
        "vat_rate": rate,
        "line_total": line_total,
        "article_id": item.get("article_id"),
        "revenue_account": item.get("revenue_account"),
        "dimensions": item.get("dimensions") or {},
      }
    )

  return NormalizeLinesResult(ok=True, rows=rows, totals={"subtotal": subtotal, "vat_amount": vat, "total": round_ore_double(subtotal + vat)})
