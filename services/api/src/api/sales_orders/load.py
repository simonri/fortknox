"""src/lib/sales-orders/load.ts (ported early by invoicing.api.01) and the `sales_order_invoiced_quantities(p_order_ids)`
RPC (db_objects: invoicing, python_service; its SQL body run as one statement): one order with its customer (masked),
its lines in sort order, the derived invoiced/remaining quantities and both progress axes."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.db import current_db_context
from api.customers.protect_personal_number import mask_embedded_customer
from api.money import to_double
from api.sales_orders.progress import delivery_progress, invoicing_progress, with_invoiced_quantities
from api.sales_orders.result import ServiceResult, fail, fail_db


async def sales_order_invoiced_quantities(session: AsyncSession, order_ids: Sequence[str]) -> list[dict[str, Any]]:
  """Invoiced quantity per order line: invoice lines of live invoices (not cancelled, not credited, not a credit note).

  The SQL function was SECURITY INVOKER, so RLS (`company_id IN (SELECT user_company_ids())`) hid another company's
  lines from a signed-in caller; a session with an acting user keeps that filter, a trusted one reads every line."""
  ctx = current_db_context(session)
  user_id = str(ctx.user_id) if ctx is not None and ctx.user_id is not None else None
  rows = await session.execute(
    text("""
      SELECT soi.sales_order_id, soi.id AS sales_order_item_id,
             COALESCE(SUM(ii.quantity) FILTER (
               WHERE i.id IS NOT NULL AND i.status NOT IN ('cancelled', 'credited') AND i.credited_invoice_id IS NULL
             ), 0) AS invoiced_qty
        FROM public.sales_order_items soi
        LEFT JOIN public.invoice_items ii ON ii.sales_order_item_id = soi.id
        LEFT JOIN public.invoices i ON i.id = ii.invoice_id
       WHERE soi.sales_order_id = ANY (CAST(:ids AS uuid[]))
         AND (CAST(:u AS uuid) IS NULL OR soi.company_id IN (SELECT public.user_company_ids()))
       GROUP BY soi.sales_order_id, soi.id
    """),
    {"ids": [str(i) for i in order_ids], "u": user_id},
  )
  return [dict(r) for r in rows.mappings()]


async def fetch_invoiced_quantities(session: AsyncSession, order_ids: Sequence[str]) -> tuple[dict[str, float] | None, Exception | None]:
  if not order_ids:
    return {}, None
  try:
    async with session.begin_nested():
      rows = await sales_order_invoiced_quantities(session, order_ids)
  except DBAPIError as e:
    return None, e
  return {str(r["sales_order_item_id"]): to_double(r["invoiced_qty"]) for r in rows}, None


def decorate(order: Mapping[str, Any], invoiced: Mapping[str, float]) -> dict[str, Any]:
  items = with_invoiced_quantities(sorted(order.get("items") or [], key=lambda i: i["sort_order"]), invoiced)
  return {**order, "items": items, "delivery_progress": delivery_progress(items), "invoicing_progress": invoicing_progress(items)}


async def load_sales_order(session: AsyncSession, company_id: Any, order_id: str) -> ServiceResult:
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT so.*, (SELECT to_jsonb(cu) FROM customers cu WHERE cu.id = so.customer_id) AS customer,
                     COALESCE((SELECT json_agg(to_jsonb(soi) ORDER BY soi.sort_order, soi.id) FROM sales_order_items soi
                                WHERE soi.sales_order_id = so.id), '[]'::json) AS items
                FROM sales_orders so WHERE so.id = CAST(:id AS uuid) AND so.company_id = CAST(:c AS uuid)
            """),
            {"id": str(order_id), "c": str(company_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return fail_db(e)
  if row is None:
    return fail("SALES_ORDER_NOT_FOUND")

  invoiced, error = await fetch_invoiced_quantities(session, [str(order_id)])
  if error is not None or invoiced is None:
    return fail_db(error or RuntimeError("invoiced quantities"))
  return ServiceResult(ok=True, order=decorate(mask_embedded_customer(pg_row(row)), invoiced))


async def load_sales_order_source_document(session: AsyncSession, company_id: Any, source_invoice_id: Any) -> tuple[dict[str, Any] | None, Exception | None]:
  """loadSalesOrderSourceDocument: {document_type, invoice_number} of the proforma or offert the order was created from,
  what its "Skapad från" row names. None when the order has none or the document is gone; a read error is returned for
  the caller to log, never to fail the order."""
  if not source_invoice_id:
    return None, None
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT document_type, invoice_number FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": str(source_invoice_id), "c": str(company_id)},
        )
      ).first()
  except DBAPIError as e:
    return None, e
  if row is None or not row.document_type:
    return None, None
  return {"document_type": row.document_type, "invoice_number": row.invoice_number}, None
