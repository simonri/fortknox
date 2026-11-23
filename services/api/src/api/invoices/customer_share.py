"""The customer's share of an invoice: ONE definition (port of src/lib/invoices/customer-share.ts, ported early by
invoicing.api.02).

Under ROT/RUT fakturamodellen the company invoices the full amount and the customer pays the total minus the
skattereduktion; the deduction is a fordran on Skatteverket carried on 1513, never on the customer. Every settlement
path records the customer share as the payment row amount, so "what is still outstanding" is measured against that
share. Its one SQL twin is invoices_derive_remaining_amount:

  remaining_amount = GREATEST(0, ROUND(total - paid_amount - deduction_total + deduction_reclaimed_total, 2))

Change both or neither. The functions here return the signed value; each writer applies the floor it needs. The
arithmetic runs on the doubles the TS used and comes back as the Decimal of the double (roundOre).
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.money import from_double, round_ore_double, to_double


def _double(value: Any) -> float:
  """`value ?? 0` as the JS number."""
  return to_double(value) if value is not None else 0.0


def _share_double(invoice: Mapping[str, Any]) -> float:
  total = to_double(invoice["total"])
  deduction = abs(_double(invoice.get("deduction_total")))
  # `!(x > 0)` also catches NaN: a non-numeric deduction reads as none.
  if not (deduction > 0):
    return total
  reclaimed_raw = abs(_double(invoice.get("deduction_reclaimed_total")))
  reclaimed = min(reclaimed_raw, deduction) if reclaimed_raw > 0 else 0.0
  # Math.sign: 0 and -0 keep their own value, NaN stays NaN.
  sign = total if total == 0 or math.isnan(total) else math.copysign(1.0, total)
  return round_ore_double(total - sign * (deduction - reclaimed))


def invoice_customer_share(invoice: Mapping[str, Any]) -> Decimal:
  """What the customer owes on the invoice: total minus the ROT/RUT deduction, plus the part of it Skatteverket later
  refused. The deduction follows the sign of the total (a credited ROT invoice owes the customer back); an invoice
  without a deduction returns its total as stored."""
  return from_double(_share_double(invoice))


def invoice_customer_outstanding(invoice: Mapping[str, Any], paid: Any) -> Decimal:
  """The customer's share still unpaid after `paid` (invoice currency), signed and unfloored."""
  return from_double(round_ore_double(_share_double(invoice) - to_double(paid)))
