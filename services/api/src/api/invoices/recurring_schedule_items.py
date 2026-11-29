"""One place that turns a validated schedule line (API, MCP, update helper) into the recurring_invoice_schedule_items
row (port of src/lib/invoices/recurring-schedule-items.ts, ported early by invoicing.api.02). A text row stores its
description only: quantity/unit/price are zeroed so the DB CHECK and the spawn (text rows never book) agree."""

from collections.abc import Mapping
from typing import Any


def to_recurring_schedule_item_row(schedule_id: Any, item: Mapping[str, Any], sort_order: int) -> dict[str, Any]:
  if item.get("line_type") == "text":
    return {
      "schedule_id": schedule_id,
      "sort_order": sort_order,
      "line_type": "text",
      "description": item.get("description") if item.get("description") is not None else "",
      "quantity": 0,
      "unit": "",
      "unit_price": 0,
      "vat_rate": None,
      "dimensions": {},
    }
  return {
    "schedule_id": schedule_id,
    "sort_order": sort_order,
    "line_type": "product",
    "description": item["description"],
    "quantity": item["quantity"],
    "unit": item["unit"],
    "unit_price": item["unit_price"],
    "vat_rate": item.get("vat_rate"),
    "dimensions": item.get("dimensions") if item.get("dimensions") is not None else {},
  }


def is_text_line(item: Mapping[str, Any]) -> bool:
  return item.get("line_type") == "text"
