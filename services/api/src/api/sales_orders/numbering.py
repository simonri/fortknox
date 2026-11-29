"""src/lib/sales-orders/ensure-order-number.ts (ported early by invoicing.api.01) and the
`generate_sales_order_number(p_company_id, p_order_id)` RPC (db_objects: invoicing, python_service), statement by
statement: OR-<n> from company_settings.next_sales_order_number, idempotent (a numbered order keeps its number) and
concurrency-safe (row lock on the order + atomic counter). Orders are not verifikationer, so a gap is harmless.

The RPC's fail-closed gate trusted a caller without auth.uid() and otherwise required a company_members row (42501);
here the caller is the session's acting user, as in api.invoices.numbering.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.invoices.numbering import guard_member
from api.parties.rpc import RpcError


async def generate_sales_order_number(session: AsyncSession, company_id: Any, order_id: Any) -> str:
  try:
    async with session.begin_nested():
      await guard_member(session, company_id)
      found = (
        await session.execute(
          text("SELECT order_number FROM sales_orders WHERE id = CAST(:o AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
          {"o": str(order_id), "c": str(company_id)},
        )
      ).first()
      if found is None:
        raise RpcError(f"Sales order {order_id} not found in company {company_id}")
      if found.order_number is not None:
        return found.order_number
      number = (
        await session.execute(
          text("""
            UPDATE company_settings SET next_sales_order_number = next_sales_order_number + 1, updated_at = now()
             WHERE company_id = CAST(:c AS uuid) RETURNING next_sales_order_number - 1
          """),
          {"c": str(company_id)},
        )
      ).scalar_one_or_none()
      if number is None:
        raise RpcError(f"Company settings not found for company {company_id}")
      final = f"OR-{number}"
      await session.execute(
        text("UPDATE sales_orders SET order_number = :n WHERE id = CAST(:o AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"n": final, "o": str(order_id), "c": str(company_id)},
      )
      return final
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def ensure_sales_order_number(session: AsyncSession, company_id: Any, order_id: Any) -> str:
  try:
    data = await generate_sales_order_number(session, company_id, order_id)
  except RpcError as e:
    raise RuntimeError(f"Failed to assign sales order number: {e.message}") from e
  if not data:
    raise RuntimeError("Failed to assign sales order number: no value returned")
  return data
