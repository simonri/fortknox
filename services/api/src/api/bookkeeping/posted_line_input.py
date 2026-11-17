"""A posted journal line as the input for a new line with the same content (src/lib/core/bookkeeping/
posted-line-input.ts, bookkeeping.api.10; ported early by bookkeeping.api.02 for recordate_entry).

Account, amounts, currency facts, text, tax code and the whole dimensions bag, with any legacy cost_center/project
alias folded in: those columns only mirror SIE dimensions 1 and 6, so a copy built from them would lose every other
dimension on the corrected entry while the storno side reverses them.
"""

from typing import Any

from api.dimensions import service as dimensions
from api.money import to_double


def posted_line_as_input(line: dict[str, Any]) -> dict[str, Any]:
  """postedLineAsInput: optional keys only when the TS spread them (truthy text, non-null numbers, a non-empty bag)."""
  bag = dimensions.normalize_line_dimensions(line)
  out: dict[str, Any] = {
    "account_number": line["account_number"],
    "debit_amount": (to_double(line["debit_amount"]) if line.get("debit_amount") is not None else 0) or 0,
    "credit_amount": (to_double(line["credit_amount"]) if line.get("credit_amount") is not None else 0) or 0,
  }
  if line.get("line_description"):
    out["line_description"] = line["line_description"]
  if line.get("currency"):
    out["currency"] = line["currency"]
  if line.get("amount_in_currency") is not None:
    out["amount_in_currency"] = to_double(line["amount_in_currency"])
  if line.get("exchange_rate") is not None:
    out["exchange_rate"] = to_double(line["exchange_rate"])
  if line.get("tax_code"):
    out["tax_code"] = line["tax_code"]
  if bag:
    out["dimensions"] = bag
  return out
