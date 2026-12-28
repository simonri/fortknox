"""The leverantörsreskontra population in one read (port of src/lib/reports/supplier-ledger-invoices.ts).

The supplier ledger, its 2440 reconciliation and the supplier drill-down read the same invoices with their payment facts
attached; the rules stay in supplier_ledger and reskontra_payments. As of a date, paid invoices provably settled by it are not
returned. Rows come in id order.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.parties.reskontra_reads import get_supplier_ledger_invoices


async def fetch_supplier_ledger_invoices(
  session: AsyncSession, company_id: UUID | str, *, as_of_date: str | None = None, supplier_id: UUID | str | None = None
) -> list[dict[str, Any]]:
  """fetchSupplierLedgerInvoices: the population live or as of a date; with `supplier_id` one supplier's invoices, each with
  its `registration_entry`. Raises on a failed read, keeping the SQLSTATE and the session usable."""
  try:
    async with session.begin_nested():
      return await get_supplier_ledger_invoices(session, company_id, as_of_date, supplier_id)
  except DBAPIError as error:
    raise db_error(error, "get_supplier_ledger_invoices failed") from error
