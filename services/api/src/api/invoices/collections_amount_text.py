"""Port of src/lib/collections/amount-text.ts: amounts on the collections screens."""

from typing import Any

from api.common.format import format_currency, format_kronor
from api.money import round_ore


def format_invoice_amount(amount: Any, currency: str | None) -> str:
  """An amount read off one invoice (what is unpaid, the claim) in the invoice's own currency: a USD invoice owes dollars, and
  format_kronor would print the same figure as kronor. Same shape as format_kronor, and identical to it for SEK or no
  currency."""
  return format_currency(round_ore(amount), currency)


__all__ = ["format_invoice_amount", "format_kronor"]
