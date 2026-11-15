"""SIE services. Stubs for the parts other modules need before import_export ports src/lib/import (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def with_sie_period_read[T](session: AsyncSession, company_id: UUID, purpose: Literal["report_export"], fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` under a ledger read lease: refused with 409 while the company has an unfinished SIE import, and the
  lease is checked to still hold before the result is returned (begin/finish_sie_period_read)."""
  raise PortStub("src/lib/import/sie-period-read.ts:withSIEPeriodRead")
