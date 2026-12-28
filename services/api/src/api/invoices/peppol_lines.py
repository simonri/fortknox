"""src/lib/invoices/peppol-lines.ts (ported early by invoicing.delta.03): which invoice rows an e-invoice carries.

A Peppol invoice line (BG-25) needs a quantity, a price and an amount, so a text row has no line to go into: free text
reaches the buyer only through the invoice note (BT-22)."""

from collections.abc import Iterable, Mapping
from typing import Any

from api.common.zod import js_trim


def is_peppol_invoice_line(item: Mapping[str, Any]) -> bool:
  return item.get("line_type") != "text"


def count_text_rows_left_out_of_peppol(items: Iterable[Mapping[str, Any]]) -> int:
  """The text rows with words in them that an e-invoice leaves out."""
  return sum(1 for item in items if not is_peppol_invoice_line(item) and js_trim(item.get("description") or "") != "")
