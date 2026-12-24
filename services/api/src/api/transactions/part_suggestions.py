"""A Bankgirot split as the bank side reads it: when it explains the whole row, and the marker such a row carries (port of
src/lib/transactions/part-suggestions.ts).

A bankgiro deposit is one row on the statement; with Open Payments' enrichment it arrives with its split, one part per payer (a
payout likewise per payee). Which open invoice each part pays is the invoice blocks' answer
(api.invoices.part_invoice_suggestions), asked through api.transactions.open_invoices. A suggestion books nothing.
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.transactions.external_id import amount_to_ore

BANKGIRO_SPLIT_METHOD = "bankgiro_split"
"""potential_match_method of a row whose parts all resolved and sum to it."""
BANKGIRO_SPLIT_CONFIDENCE = 0.95
"""potential_match_confidence that goes with BANKGIRO_SPLIT_METHOD."""


class PartSuggestion(TypedDict):
  seq: int
  """The part's position, from 1 (bank_transaction_parts.seq)."""
  suggested_invoice_id: str | None
  suggested_supplier_invoice_id: str | None
  suggestion_reason: str | None


def split_is_complete(parent_amount: Any, parts: Sequence[Mapping[str, Any]], suggestions: Sequence[Mapping[str, Any]]) -> bool:
  """True when the split explains the whole row: two or more parts, every part with a suggestion, and the parts summing to the
  row's amount. A single part keeps the single-invoice path."""
  if len(parts) < 2 or len(suggestions) != len(parts):
    return False
  if not all(s["suggested_invoice_id"] or s["suggested_supplier_invoice_id"] for s in suggestions):
    return False
  return sum(amount_to_ore(p["amount"]) for p in parts) == amount_to_ore(parent_amount)
