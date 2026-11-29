"""src/lib/sales-orders/register-delivery.ts (ported early by invoicing.api.02): register delivered quantities on a
confirmed (or already fully invoiced) order.

Quantities are CUMULATIVE (the new delivered_qty), so a retried request is idempotent. Every line whose delivered
quantity increases records the delivery date as its own last_delivery_date; the header's is the latest across lines
and display-only. Invoices take the delivery date from the lines they cover (ML 17 kap 24 § p.7, ML 8 kap 21-23 §).
There is no inventory: nothing is booked.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.money import from_double
from api.sales_orders.load import load_sales_order
from api.sales_orders.progress import qty_greater
from api.sales_orders.result import ServiceResult, code_from_pg_error, fail, fail_db


def _qty(value: Any) -> Any:
  return from_double(value) if isinstance(value, float) else value


async def register_sales_order_delivery(session: AsyncSession, *, company_id: Any, order_id: str, input_: Mapping[str, Any]) -> ServiceResult:
  current = await load_sales_order(session, company_id, order_id)
  if not current.ok:
    return current
  order = current.order or {}
  if order["status"] not in ("confirmed", "completed"):
    return fail("SALES_ORDER_INVALID_STATE", {"status": order["status"], "action": "deliver"})

  items = {str(i["id"]): i for i in order.get("items") or []}
  delivery_date = input_.get("delivery_date") or today_iso_stockholm()
  increased: set[str] = set()
  for line in input_["lines"]:
    item = items.get(str(line["sales_order_item_id"]))
    if item is None:
      return fail("SALES_ORDER_LINE_NOT_FOUND", {"sales_order_item_id": line["sales_order_item_id"]})
    if item.get("line_type") == "text":
      continue
    if qty_greater(line["delivered_qty"], item["quantity"]):
      return fail("SALES_ORDER_OVER_DELIVERED", {"sales_order_item_id": item["id"], "quantity": item["quantity"], "delivered_qty": line["delivered_qty"]})
    if qty_greater(line["delivered_qty"], item["delivered_qty"]):
      increased.add(str(item["id"]))

  for line in input_["lines"]:
    item = items.get(str(line["sales_order_item_id"]))
    if item is None or item.get("line_type") == "text":
      continue
    sets: dict[str, Any] = {"delivered_qty": _qty(line["delivered_qty"])}
    if str(item["id"]) in increased:
      sets["last_delivery_date"] = delivery_date
    assignment = "delivered_qty = :delivered_qty" + (
      ", last_delivery_date = CAST(CAST(:last_delivery_date AS text) AS date)" if "last_delivery_date" in sets else ""
    )
    # Optimistic predicate on the quantity read above: two concurrent cumulative registrations must not let the later
    # write regress the earlier one.
    try:
      async with session.begin_nested():
        updated = (
          await session.execute(
            text(f"""
              UPDATE sales_order_items SET {assignment}
              WHERE id = CAST(:_id AS uuid) AND company_id = CAST(:_c AS uuid) AND delivered_qty = :_prev RETURNING id
            """),
            {**sets, "_id": str(item["id"]), "_c": str(company_id), "_prev": _qty(item["delivered_qty"])},
          )
        ).all()
    except DBAPIError as e:
      code = code_from_pg_error(e)
      return fail(code) if code else fail_db(e)
    if not updated:
      return fail("SALES_ORDER_INVALID_STATE", {"action": "deliver", "sales_order_item_id": item["id"], "reason": "delivered quantity changed concurrently"})

  if increased:
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE sales_orders SET last_delivery_date = CAST(CAST(:d AS text) AS date) WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"d": delivery_date, "id": order_id, "c": str(company_id)},
        )
    except DBAPIError as e:
      return fail_db(e)

  return await load_sales_order(session, company_id, order_id)
