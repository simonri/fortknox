"""src/lib/collections/eligibility.ts (invoicing.api.18), in part: `collection_claim`, ported early by invoicing.delta.02
because the customer's reminder page reads what is left to pay from it."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.invoices.rounding import get_amount_to_pay
from api.money import from_double, round_ore_double, to_double

__all__ = ["CollectionClaim", "collection_claim"]


@dataclass(frozen=True, slots=True)
class CollectionClaim:
  # What the customer was asked to pay, as printed.
  amount: Decimal
  # The VAT inside `amount`, pro rata.
  vat_amount: Decimal
  # The customer's share still unpaid, never above `amount`.
  remaining: Decimal


def collection_claim(invoice: Mapping[str, Any], company_ore_rounding: bool | None) -> CollectionClaim:
  """collectionClaim: the printed amount due, its VAT pro rata, and what is still unpaid of it. `remaining` is the
  printed amount less what the customer has paid, so it never disagrees with the amount by the öresavrundning."""
  company = {"ore_rounding": True if company_ore_rounding is None else company_ore_rounding}
  amount = round_ore_double(to_double(get_amount_to_pay(invoice, company).to_pay))
  total = to_double(invoice["total"])
  vat_amount = round_ore_double(to_double(invoice["vat_amount"]) * amount / total) if total > 0 else 0.0
  remaining = round_ore_double(max(0.0, min(amount, amount - to_double(invoice.get("paid_amount") or 0))))
  return CollectionClaim(amount=from_double(amount), vat_amount=from_double(max(0.0, min(vat_amount, amount))), remaining=from_double(remaining))
