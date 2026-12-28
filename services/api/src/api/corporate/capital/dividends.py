"""The dividend register (ABL 17-18 kap.) (src/lib/bolaget/capital/dividends.ts, corporate.api.02).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def create_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createDividend: input_ a DividendCreateIn. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/dividends.ts:createDividend")


async def book_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """bookDividend: input_ a DividendBookBody with dividend_id. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/dividends.ts:bookDividend")


async def pay_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """payDividend: input_ a DividendPayBody with dividend_id. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/dividends.ts:payDividend")


async def cancel_dividend(ctx: OperationContext, dividend_id: str) -> OperationOutcome:
  """cancelDividend. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/dividends.ts:cancelDividend")


async def list_ledger_dividend_payouts(session: AsyncSession, company_id: UUID, year: int) -> list[dict[str, Any]]:
  """listLedgerDividendPayouts: Payouts in the ledger no dividend in the register covers. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/dividends.ts:listLedgerDividendPayouts")


async def record_ledger_dividend(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """recordLedgerDividend: input_ a LedgerDividendBody. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/dividends.ts:recordLedgerDividend")
