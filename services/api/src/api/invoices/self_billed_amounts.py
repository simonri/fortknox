"""The amounts of a received self-billing invoice (mottagen självfaktura): src/lib/invoices/self-billed-amounts.ts, ported
early by invoicing.delta.05. One place for the registration (self_billed_sale) and the editor's Summering.

Each line's net is the whole-öre rule build_invoice_write_data applies (compute_line_net; the self-billed item shape carries
no discount). The VAT is the customer's document's: on the summed base per rate, or the figure the document states, spread
over the lines (api.vat.document_vat, crm#1367). Rates are in percent, as the self-billed items carry them."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from api.invoices.line_amounts import compute_line_net
from api.money import js_math_round, round_ore_double, to_double
from api.vat.document_vat import allocate_document_vat


@dataclass(frozen=True, slots=True)
class SelfBilledAmounts:
  """`lines` ({line_total, vat_rate, vat_amount}) and `by_rate` ({rate, base, vat}), rates in percent, highest first; not ok
  carries the mismatch `details` of a stated VAT that does not fit, its rate a fraction."""

  ok: bool
  lines: list[dict[str, Any]] = field(default_factory=list)
  subtotal: float = 0.0
  vat_amount: float = 0.0
  total: float = 0.0
  by_rate: list[dict[str, Any]] = field(default_factory=list)
  details: dict[str, Any] | None = None


def _sum(values: Sequence[float]) -> float:
  total = 0.0
  for value in values:
    total = total + value
  return round_ore_double(total)


def self_billed_sale_amounts(items: Sequence[Mapping[str, Any]], default_rate: Any, stated_vat: Sequence[Mapping[str, Any]] | None = None) -> SelfBilledAmounts:
  # Rounded here too until invoicing.delta.07 brings compute_line_net to the whole-öre net of a line without a discount.
  nets = [round_ore_double(compute_line_net(item["quantity"], item["unit_price"])) for item in items]
  rates = [item["vat_rate"] if item.get("vat_rate") is not None else default_rate for item in items]
  allocated = allocate_document_vat(
    [{"lineTotal": net, "rate": to_double(rate) / 100} for net, rate in zip(nets, rates, strict=True)],
    None if stated_vat is None else [{"rate": to_double(entry["vat_rate"]) / 100, "vatAmount": entry["vat_amount"]} for entry in stated_vat],
  )
  if not allocated.ok:
    return SelfBilledAmounts(ok=False, details=allocated.details)
  lines = [{"line_total": net, "vat_rate": rate, "vat_amount": vat} for net, rate, vat in zip(nets, rates, allocated.line_vat, strict=True)]
  subtotal = _sum(nets)
  vat_amount = _sum(allocated.line_vat)
  return SelfBilledAmounts(
    ok=True,
    lines=lines,
    subtotal=subtotal,
    vat_amount=vat_amount,
    total=round_ore_double(subtotal + vat_amount),
    by_rate=[{"rate": js_math_round(group["rate"] * 100), "base": group["base"], "vat": group["vat"]} for group in allocated.by_rate],
  )
