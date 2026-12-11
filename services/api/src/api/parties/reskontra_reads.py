"""The leverantörsreskontra read (migration 20261023094010): get_supplier_ledger_invoices, a db_objects python_service
row of parties.

Stub (PLAN 4.10): parties owns the port; platform.tests.11's reskontra-population pg test needs it.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_supplier_ledger_invoices(session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None) -> list[dict[str, Any]]:
  """The leverantörsreskontra's supplier invoice rows, rows provably settled by the date left out, in id order."""
  raise PortStub("function:get_supplier_ledger_invoices")
