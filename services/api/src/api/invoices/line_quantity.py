"""The quantity rule for a product row on an invoice, quote or proforma (src/lib/invoices/line-quantity.ts), one
definition for every door (the API schema and the MCP tools; the editor has its own copy in
apps/web/src/lib/invoices/line-quantity.ts).

Zero and negative quantities are allowed (#3553), as negative unit prices always were: a 0 x 0 row carries information on
a Peppol invoice, where text rows do not travel, and a negative quantity at a positive price is the line deduction EN 16931
accepts (BR-27 refuses only a negative item price).

Two rows keep a positive quantity:

- a row with a skattereduktion (ROT, RUT, grön teknik): each claim sums its positive rows only (compute_deduction gives a
  row that nets to zero or less no deduction) and adds every row's hours, so a negative row would leave the claim and its
  hours above the work actually billed;
- a row from a sales order line, refused only when negative: the order counts invoiced quantities by summing them, so a
  negative row would lower what it counts as invoiced.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

type LineQuantityIssue = Literal["not_a_number", "deduction_needs_positive", "negative_on_order_line"]

# The API's English message per issue (the editor translates its own).
LINE_QUANTITY_MESSAGES: dict[LineQuantityIssue, str] = {
  "not_a_number": "Quantity must be a number",
  "deduction_needs_positive": "A row with a tax deduction (ROT, RUT, grön teknik) needs a positive quantity",
  "negative_on_order_line": "Quantity on a sales order line cannot be negative",
}


def line_quantity_issue(item: Any) -> LineQuantityIssue | None:
  """lineQuantityIssue over a row with quantity, deduction_type and sales_order_item_id: a mapping or a schema."""

  def field(name: str) -> Any:
    return item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)

  quantity = field("quantity")
  if not isinstance(quantity, int | float | Decimal) or isinstance(quantity, bool) or not math.isfinite(quantity):
    return "not_a_number"
  if field("deduction_type") and quantity <= 0:
    return "deduction_needs_positive"
  if field("sales_order_item_id") and quantity < 0:
    return "negative_on_order_line"
  return None
