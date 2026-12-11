"""The kundreskontra read (migration 20261023093950): get_ar_ledger_invoices, a db_objects
python_service row of invoicing.

Stub (PLAN 4.10): invoicing owns the port; platform.tests.11's reskontra-population pg test needs it.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_ar_ledger_invoices(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, customer_id: UUID | str | None = None
) -> list[dict[str, Any]]:
  """The kundreskontra's invoice rows: the live statuses (plus paid ROT/RUT invoices Skatteverket still owes on), or as
  of a date, rows the report would drop left out, in the report's first-seen customer order."""
  raise PortStub("function:get_ar_ledger_invoices")
