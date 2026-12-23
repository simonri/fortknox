"""src/lib/invoices/rounding.ts (ported early by invoicing.api.01): öresavrundning of the displayed total and the
amount the customer is asked to pay.

Öresavrundning is display-only: the stored total keeps its öre and the verifikat books the residual on 3740 at
payment. Enabled by `invoice.ore_rounding ?? company.ore_rounding ?? true`, SEK only; half a krona rounds away from
zero (`Math.sign(t) * Math.round(Math.abs(t))`). The amounts are the TS's doubles, returned as Decimals.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common.port_stub import PortStub
from api.money import from_double, js_math_round, to_double


def get_display_total(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> dict[str, Any]:
  """{displayed, rounding_delta, applies} (the TS's DisplayTotal, snake-cased as its callers read it)."""
  enabled = invoice.get("ore_rounding")
  if enabled is None and company is not None:
    enabled = company.get("ore_rounding")
  if enabled is None:
    enabled = True
  total = to_double(invoice["total"])
  if not enabled or invoice.get("currency") != "SEK":
    return {"displayed": from_double(total), "rounding_delta": from_double(0.0), "applies": False}
  rounded = math.copysign(1.0, total) * js_math_round(abs(total)) if total != 0 else total
  if rounded == total:
    return {"displayed": from_double(total), "rounding_delta": from_double(0.0), "applies": False}
  return {"displayed": from_double(rounded), "rounding_delta": from_double(js_math_round((rounded - total) * 100) / 100), "applies": True}


@dataclass(frozen=True, slots=True)
class AmountToPay:
  """The öre-rounded display total, whether a ROT/RUT deduction applies, and what the customer owes (`to_pay`)."""

  rounding: dict[str, Any]
  deduction_applies: bool
  to_pay: Any


def get_amount_to_pay(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> AmountToPay:
  """getDisplayTotal, then minus the ROT/RUT deduction (fakturamodellen) unless the invoice is a credit note."""
  rounding = get_display_total(invoice, company)
  deduction = to_double(invoice.get("deduction_total") or 0)
  deduction_applies = not invoice.get("credited_invoice_id") and deduction > 0
  to_pay = from_double(js_math_round((to_double(rounding["displayed"]) - deduction) * 100) / 100) if deduction_applies else rounding["displayed"]
  return AmountToPay(rounding=rounding, deduction_applies=deduction_applies, to_pay=to_pay)


def has_ore_to_round(document: Mapping[str, Any]) -> bool:
  """hasOreToRound: whether a kronor document's total has öre an öresavrundning would take. `document`: {currency, total}.
  Stub (PLAN 4.10), needed by bookkeeping.api.15 (ledger_carried_sek.carried_sek_of); invoicing's delta of this file
  ports it."""
  raise PortStub("src/lib/bookkeeping/invoice-rounding.ts:hasOreToRound")
