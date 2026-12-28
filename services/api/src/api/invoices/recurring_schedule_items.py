"""One place that turns a validated schedule line (API, MCP, update helper) into the recurring_invoice_schedule_items
row (port of src/lib/invoices/recurring-schedule-items.ts, ported early by invoicing.api.02). A text row stores its
description only: quantity/unit/price are zeroed so the DB CHECK and the spawn (text rows never book) agree."""

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# The refusal every door returns for a foreign or unknown article.
RECURRING_ARTICLE_INVALID_MESSAGE = "Article not found in this company: pick one from the article register or drop article_id"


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
      "article_id": None,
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
    "article_id": item.get("article_id"),
  }


def is_text_line(item: Mapping[str, Any]) -> bool:
  return item.get("line_type") == "text"


async def find_foreign_recurring_article_ids(session: AsyncSession, company_id: Any, items: Iterable[Mapping[str, Any]]) -> list[str]:
  """The article ids on product lines that are not this company's articles. The tenancy check of every door that writes
  schedule lines: the FK on article_id proves the article exists, not that it belongs to the company. Empty = every link
  is valid; a failed read raises its DBAPIError with the session usable."""
  ids = list(dict.fromkeys(str(item["article_id"]) for item in items if not is_text_line(item) and item.get("article_id")))
  if not ids:
    return []
  async with session.begin_nested():
    rows = await session.execute(
      text("SELECT id FROM articles WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"), {"c": str(company_id), "ids": ids}
    )
    found = {str(row.id) for row in rows}
  return [article_id for article_id in ids if article_id.lower() not in found]
