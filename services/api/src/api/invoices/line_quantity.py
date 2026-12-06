"""The quantity rule for a product row on an invoice, quote or proforma (lib/invoices/line-quantity.ts,
invoicing.api.24).

Typed stub, ported early by platform.delta.03 for lib/api/schemas.ts (stubs/platform.csv). Zero and negative
quantities are allowed, except a non-positive one on a skattereduktion row and a negative one on a sales order row.
"""

import math
from typing import Any, Literal

type LineQuantityIssue = Literal["not_a_number", "deduction_needs_positive", "negative_on_order_line"]

# The API's English message per issue (the editor translates its own).
LINE_QUANTITY_MESSAGES: dict[LineQuantityIssue, str] = {
  "not_a_number": "Quantity must be a number",
  "deduction_needs_positive": "A row with a tax deduction (ROT, RUT, grön teknik) needs a positive quantity",
  "negative_on_order_line": "Quantity on a sales order line cannot be negative",
}


def line_quantity_issue(item: Any) -> LineQuantityIssue | None:
  quantity = getattr(item, "quantity", None)
  if not isinstance(quantity, int | float) or isinstance(quantity, bool) or not math.isfinite(quantity):
    return "not_a_number"
  if getattr(item, "deduction_type", None) and quantity <= 0:
    return "deduction_needs_positive"
  if getattr(item, "sales_order_item_id", None) and quantity < 0:
    return "negative_on_order_line"
  return None
