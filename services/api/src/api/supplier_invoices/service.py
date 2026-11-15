"""Supplier invoice services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_next_arrival_number(session: AsyncSession, company_id: UUID) -> int:
  """The `get_next_arrival_number(p_company_id)` RPC (db_objects: purchasing, python_service; called by
  src/lib/supplier-invoices/create.ts and credit.ts): the next ankomstnummer for the company. A caller with a user in
  its context must be a member of the company (42501)."""
  raise PortStub("function:get_next_arrival_number")
