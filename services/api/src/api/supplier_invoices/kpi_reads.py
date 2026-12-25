"""Port of the get_kpi_supplier_invoices RPC (db_objects: purchasing, python_service; Accounted migration
20261023094020): the invoices behind the KPI report's "Största leverantörer"."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def get_kpi_supplier_invoices(session: AsyncSession, company_id: UUID | str, from_date: str, to_date: str) -> list[dict[str, Any]]:
  """The period's supplier invoices in id order, credited ones left out: {supplier_id, supplier_name, total, total_sek,
  currency, exchange_rate}. aggregate_top_suppliers' sums and its order for ties depend on the id order."""
  found = await session.execute(
    text("""
      SELECT si.supplier_id::text AS supplier_id, s.name AS supplier_name, si.total, si.total_sek, si.currency, si.exchange_rate
        FROM supplier_invoices si
        LEFT JOIN suppliers s ON s.id = si.supplier_id
       WHERE si.company_id = CAST(CAST(:c AS text) AS uuid)
         AND si.invoice_date >= CAST(CAST(:from_date AS text) AS date)
         AND si.invoice_date <= CAST(CAST(:to_date AS text) AS date)
         AND si.status <> 'credited'
       ORDER BY si.id
    """),
    {"c": str(company_id), "from_date": from_date, "to_date": to_date},
  )
  return [dict(row) for row in found.mappings()]
