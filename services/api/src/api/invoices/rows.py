"""Invoice row reads as Accounted's PostgREST selects returned them (invoicing.api.01)."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.invariants.uuid import is_uuid

# items:invoice_items(*) in a stable order (PostgREST returned the physical order).
ITEMS_JSON = (
  "COALESCE((SELECT json_agg(to_jsonb(ii) ORDER BY ii.sort_order, ii.created_at, ii.id) FROM invoice_items ii WHERE ii.invoice_id = i.id), '[]'::json)"
)
CUSTOMER_JSON = "(SELECT to_jsonb(cu) FROM customers cu WHERE cu.id = i.customer_id)"


async def select_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()`: the row as PostgREST's JSON or None. A database error propagates."""
  row = (await session.execute(text(sql), params)).mappings().first()
  return pg_row(row) if row is not None else None


async def select_invoice_columns(session: AsyncSession, invoice_id: str, company_id: UUID | str, columns: str) -> dict[str, Any] | None:
  """`.from('invoices').select(columns).eq('id', id).eq('company_id', companyId)`: None for no row, and for an id
  that is not a uuid (PostgREST's 22P02 the routes read as not found)."""
  if not is_uuid(invoice_id):
    return None
  return await select_one(
    session, f"SELECT {columns} FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)", {"id": invoice_id, "c": str(company_id)}
  )


async def select_invoice_with_customer_and_items(session: AsyncSession, invoice_id: str, company_id: UUID | str | None = None) -> dict[str, Any] | None:
  """`select('*, customer:customers(*), items:invoice_items(*)')` by id (and company when given)."""
  if not is_uuid(invoice_id):
    return None
  company_filter = " AND i.company_id = CAST(:c AS uuid)" if company_id is not None else ""
  return await select_one(
    session,
    f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid){company_filter}",
    {"id": invoice_id, "c": str(company_id) if company_id is not None else None},
  )
