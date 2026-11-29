"""src/lib/sales-orders/transitions.ts (ported early by invoicing.api.02): the kundorder header state machine.

`completed` is never set here: the DB maintains it (refresh_sales_order_completion) from the derived invoiced
quantities, and flips it back to `confirmed` when a linked invoice is cancelled or credited.

  draft      -confirm-> confirmed
  draft      -cancel--> cancelled
  confirmed  -cancel--> cancelled   (refused while linked invoices exist)
  cancelled  -reopen--> draft       (refused while linked invoices exist)

refresh_sales_order_completion is the kept SQL function the completion triggers run (0003_reviewed_functions); the
confirm transition calls that same function, as the TS called the RPC, so there is one definition of completion.
"""

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.sales_orders.load import load_sales_order
from api.sales_orders.result import ServiceResult, fail, fail_db
from api.sales_orders.write import has_open_invoices

type SalesOrderTransition = Literal["confirm", "cancel", "reopen"]

_ALLOWED: dict[str, tuple[tuple[str, ...], str]] = {
  "confirm": (("draft",), "confirmed"),
  "cancel": (("draft", "confirmed"), "cancelled"),
  "reopen": (("cancelled",), "draft"),
}


async def transition_sales_order(session: AsyncSession, *, company_id: Any, order_id: str, action: SalesOrderTransition) -> ServiceResult:
  current = await load_sales_order(session, company_id, order_id)
  if not current.ok:
    return current
  order = current.order or {}
  allowed_from, to = _ALLOWED[action]
  if order["status"] not in allowed_from:
    return fail("SALES_ORDER_INVALID_STATE", {"status": order["status"], "action": action})

  if action in ("cancel", "reopen"):
    is_open, error = await has_open_invoices(session, company_id, order_id)
    if error is not None:
      return fail_db(error)
    if is_open:
      return fail("SALES_ORDER_HAS_INVOICES")
  if action == "confirm" and not order.get("customer_id"):
    return fail("SALES_ORDER_CUSTOMER_MISSING")

  now = datetime.now(UTC)
  # undefined keys were dropped by the TS update; null keys clear the column.
  sets: dict[str, Any] = {"status": to}
  if action == "confirm":
    sets["confirmed_at"] = now
  elif action == "reopen":
    sets["confirmed_at"] = None
  if action == "cancel":
    sets["cancelled_at"] = now
  elif action == "reopen":
    sets["cancelled_at"] = None
  if action == "reopen":
    sets["completed_at"] = None
  assignments = ", ".join(f"{k} = :{k}" for k in sets)
  # Compare-and-set on the status read above so two concurrent transitions cannot both win.
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text(f"UPDATE sales_orders SET {assignments} WHERE id = CAST(:_id AS uuid) AND company_id = CAST(:_c AS uuid) AND status = :_s RETURNING id"),
          {**sets, "_id": order_id, "_c": str(company_id), "_s": order["status"]},
        )
      ).all()
  except DBAPIError as e:
    return fail_db(e)
  if not updated:
    return fail("SALES_ORDER_INVALID_STATE", {"status": order["status"], "action": action})

  if action == "confirm":
    # Hand-linked invoice lines may already cover the order: evaluate completion now. Best effort (the TS ignored the
    # RPC's answer); the triggers keep it honest afterwards.
    try:
      async with session.begin_nested():
        await session.execute(text("SELECT public.refresh_sales_order_completion(CAST(:id AS uuid))"), {"id": order_id})
    except DBAPIError:
      pass

  return await load_sales_order(session, company_id, order_id)
