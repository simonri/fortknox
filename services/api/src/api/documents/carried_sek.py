"""Stub (PLAN 4.10): the document_carried_sek RPC (db_objects python_service, module documents), read by
src/lib/bookkeeping/ledger-carried-sek.ts."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def document_carried_sek(session: AsyncSession, company_id: UUID, side: str, document_id: UUID) -> dict[str, Any]:
  """What the ledger carries for a customer ('customer') or supplier ('supplier') invoice: {ok, sek, ...}."""
  raise PortStub("function:document_carried_sek")
