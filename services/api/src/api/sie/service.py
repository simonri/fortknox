"""SIE services. Stubs for the parts other modules need before import_export ports src/lib/import (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def with_sie_period_read[T](session: AsyncSession, company_id: UUID, purpose: Literal["report_export"], fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` under a ledger read lease: refused with 409 while the company has an unfinished SIE import, and the
  lease is checked to still hold before the result is returned (begin/finish_sie_period_read)."""
  raise PortStub("src/lib/import/sie-period-read.ts:withSIEPeriodRead")


async def mark_entry_as_opening_balance(session: AsyncSession, company_id: UUID, entry_id: UUID) -> dict[str, Any]:
  """The `mark_entry_as_opening_balance(p_company_id, p_entry_id)` RPC (db_objects: import_export, python_service):
  marks a posted manual IB verifikat as the period's opening balance. A signed-in caller that is not a member of the
  company is refused with sqlstate 42501 before any work; the trusted server path (no user) skips that guard and then
  fails on the domain checks (e.g. 'Journal entry not found' for another company's entry)."""
  raise PortStub("function:mark_entry_as_opening_balance")
