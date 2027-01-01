"""Reads the Hem islands share (port of src/app/(dashboard)/hem-reads.ts).

The islands would otherwise run these queries once each per page load. One HemReads lives for the length of one request
and keeps every answer, so whichever island asks first pays and the other reuses it. Each read answers the raw result,
its error included, so an island decides for itself what a failed read means.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import Row, Select, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.models.banking import BankConnection, Transaction
from api.models.import_export import SieImport
from api.models.purchasing import InvoiceInboxItem
from api.reconciliation.db import attempt

type Read[T] = tuple[T | None, DBAPIError | None]


class HemReads:
  def __init__(self, session: AsyncSession, company_id: UUID) -> None:
    self._session = session
    self._company_id = company_id
    self._answers: dict[str, Read[Any]] = {}

  async def active_bank_connections(self) -> Read[Sequence[Row[Any]]]:
    """Rows of `id, status, consent_expires, bank_name, last_sie_sweep`."""
    if "bank_connections" not in self._answers:
      c = BankConnection
      statement = select(c.id, c.status, c.consent_expires, c.bank_name, c.last_sie_sweep).where(c.company_id == self._company_id, c.status == "active")

      async def run() -> Sequence[Row[Any]]:
        return (await self._session.execute(statement)).all()

      self._answers["bank_connections"] = await attempt(self._session, run)
    return self._answers["bank_connections"]

  async def _count(self, name: str, statement: Select[tuple[int]]) -> Read[int]:
    if name not in self._answers:

      async def run() -> int:
        return (await self._session.execute(statement)).scalar_one()

      self._answers[name] = await attempt(self._session, run)
    return self._answers[name]

  async def transaction_count(self) -> Read[int]:
    return await self._count("transactions", select(func.count(Transaction.id)).where(Transaction.company_id == self._company_id))

  async def completed_sie_import_count(self) -> Read[int]:
    return await self._count("sie_imports", select(func.count(SieImport.id)).where(SieImport.company_id == self._company_id, text(SIE_IMPORT_IN_PLACE_SQL)))

  async def inbox_item_count(self) -> Read[int]:
    return await self._count("inbox_items", select(func.count(InvoiceInboxItem.id)).where(InvoiceInboxItem.company_id == self._company_id))
