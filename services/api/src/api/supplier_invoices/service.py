"""Supplier invoice services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_next_arrival_number(session: AsyncSession, company_id: UUID) -> int:
  """The `get_next_arrival_number(p_company_id)` RPC (db_objects: purchasing, python_service; called by
  src/lib/supplier-invoices/create.ts and credit.ts): the next ankomstnummer for the company. A caller with a user in
  its context must be a member of the company (42501)."""
  raise PortStub("function:get_next_arrival_number")


async def rotate_company_inbox(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `rotate_company_inbox(p_company_id)` RPC (db_objects: purchasing, python_service): retire the company's
  active inbox address and create a new active `company_inboxes` row, returned. Owner/admin only (sqlstate 42501 for
  anyone else, including a caller without a user); a signed-in caller that is not a member of the company is refused
  first with sqlstate 42501 'caller is not a member of company ...'."""
  raise PortStub("function:rotate_company_inbox")
