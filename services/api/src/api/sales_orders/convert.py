"""src/lib/sales-orders/convert-to-sales-order.ts (ported early by invoicing.api.01): proforma or offert -> kundorder,
the "Skapa order" action on both. Copies header + lines into a new DRAFT order (source_invoice_id back-pointer); only one
live order per source.

- proforma: marked cancelled (the order now carries the agreement).
- quote: stays as the customer's accepted agreement, flipped to quote_status 'accepted' with a compare-and-set on the
  decision that was read. A declined quote must be re-opened first; a quote with a live converted invoice is refused.

Order lines have no ROT/RUT or periodisering fields and no negative quantities: a source carrying any of those is
refused (SALES_ORDER_SOURCE_UNSUPPORTED_LINES) instead of silently losing the skattereduktion or the accrual.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.invoices.rows import ITEMS_JSON
from api.money import to_double
from api.sales_orders import write
from api.sales_orders.result import ServiceResult, code_from_pg_error, fail, fail_db


def _qty(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


async def convert_to_sales_order(session: AsyncSession, *, company_id: Any, user_id: Any, invoice_id: str) -> ServiceResult:
  company = str(company_id)
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(f"SELECT i.*, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)"),
            {"id": invoice_id, "c": company},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return fail_db(e)
  if row is None:
    return fail("INVOICE_NOT_FOUND")
  source = pg_row(row)
  is_quote = source["document_type"] == "quote"
  if source["document_type"] != "proforma" and not is_quote:
    return fail("SALES_ORDER_SOURCE_NOT_PROFORMA")
  if source["status"] == "cancelled":
    return fail("SALES_ORDER_SOURCE_ALREADY_CONVERTED")
  if is_quote and source.get("quote_status") == "declined":
    return fail("INVOICE_CONVERT_QUOTE_DECLINED")

  # One live order per source; a cancelled order frees the source again.
  try:
    async with session.begin_nested():
      count = (
        await session.execute(
          text("SELECT count(*) FROM sales_orders WHERE company_id = CAST(:c AS uuid) AND source_invoice_id = CAST(:id AS uuid) AND status <> 'cancelled'"),
          {"c": company, "id": invoice_id},
        )
      ).scalar_one()
  except DBAPIError as e:
    return fail_db(e)
  if count > 0:
    return fail("SALES_ORDER_SOURCE_ALREADY_CONVERTED")

  if is_quote:
    # The sale must not exist both as a live invoice and as an order.
    try:
      async with session.begin_nested():
        invoiced = (
          await session.execute(
            text("SELECT id FROM invoices WHERE company_id = CAST(:c AS uuid) AND converted_from_id = CAST(:id AS uuid) AND status <> 'cancelled' LIMIT 1"),
            {"c": company, "id": invoice_id},
          )
        ).first()
    except DBAPIError as e:
      return fail_db(e)
    if invoiced is not None:
      return fail("INVOICE_QUOTE_ALREADY_INVOICED")

  if not source.get("customer_id"):
    return fail("SALES_ORDER_CUSTOMER_MISSING")

  source_items = sorted(source.get("items") or [], key=lambda i: i["sort_order"])
  unsupported = [
    item
    for item in source_items
    if (item.get("line_type") or "product") == "product"
    and (
      bool(item.get("deduction_type"))
      or bool(item.get("accrual_period_start"))
      or bool(item.get("accrual_period_end"))
      or bool(item.get("accrual_balance_account"))
      or _qty(item.get("quantity")) < 0
    )
  ]
  if unsupported:
    return fail(
      "SALES_ORDER_SOURCE_UNSUPPORTED_LINES",
      {
        "lines": [
          {
            "invoice_item_id": item["id"],
            "deduction_type": item.get("deduction_type"),
            "accrual": bool(item.get("accrual_period_start") or item.get("accrual_period_end")),
            "quantity": item.get("quantity"),
          }
          for item in unsupported
        ]
      },
    )

  items = [
    {
      "line_type": item.get("line_type") or "product",
      "description": item.get("description"),
      "quantity": 0 if item.get("line_type") == "text" else item.get("quantity"),
      "unit": item.get("unit") or "st",
      "unit_price": item.get("unit_price"),
      "discount_percent": item.get("discount_percent"),
      "vat_rate": item.get("vat_rate"),
      "article_id": item.get("article_id"),
      "revenue_account": item.get("revenue_account"),
      "dimensions": item.get("dimensions") or {},
    }
    for item in source_items
  ]
  if not items:
    return fail("SALES_ORDER_NOTHING_TO_INVOICE")

  created = await write.create_sales_order(
    session,
    company_id=company,
    user_id=user_id,
    source_invoice_id=invoice_id,
    input_={
      "customer_id": source["customer_id"],
      "currency": source.get("currency"),
      "your_reference": source.get("your_reference"),
      "our_reference": source.get("our_reference"),
      # The buyer's Märkning travels with the agreement, onto the invoices the order produces.
      "invoice_marking": source.get("invoice_marking"),
      "notes": source.get("notes"),
      "default_dimensions": source.get("default_dimensions") or {},
      "items": items,
    },
  )
  if not created.ok:
    # The database holds the atomic guards: a second live order for the source, or a live converted invoice on the
    # quote, refuses the insert with a code even when the pre-checks above raced with another conversion.
    if created.db_error is not None:
      code = code_from_pg_error(created.db_error)
      if code:
        return fail(code)
    return created
  order = created.order or {}

  # Compare-and-set so a concurrent cancel or quote decision cannot both succeed; on a lost race the fresh draft order
  # is removed again.
  try:
    async with session.begin_nested():
      if is_quote:
        marked = (
          await session.execute(
            text("""
              UPDATE invoices SET quote_status = 'accepted', quote_decided_at = CAST(CAST(:decided AS text) AS timestamptz)
               WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND quote_status = :prev AND status <> 'cancelled'
              RETURNING id
            """),
            {"decided": source.get("quote_decided_at") or datetime.now(UTC).isoformat(), "id": invoice_id, "c": company, "prev": source.get("quote_status")},
          )
        ).all()
      else:
        marked = (
          await session.execute(
            text(
              "UPDATE invoices SET status = 'cancelled' WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status <> 'cancelled' RETURNING id"
            ),
            {"id": invoice_id, "c": company},
          )
        ).all()
      mark_error: DBAPIError | None = None
  except DBAPIError as e:
    marked, mark_error = [], e
  if not marked:
    try:
      async with session.begin_nested():
        await session.execute(
          text("DELETE FROM sales_orders WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": order["id"], "c": company}
        )
    except DBAPIError:
      pass
    if mark_error is not None:
      return fail_db(mark_error)
    return fail("SALES_ORDER_SOURCE_ALREADY_CONVERTED")

  return created
