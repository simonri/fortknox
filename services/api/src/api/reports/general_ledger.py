"""The huvudbok (src/lib/reports/general-ledger.ts, reports.api.05).

Stub (PLAN 4.10): reports owns the port; the unexplained reskontra checks (reconciliation.api.05) read it.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def generate_general_ledger(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  account_from: str | None = None,
  account_to: str | None = None,
  *,
  dimensions: Mapping[str, str] | None = None,
  from_date: str | None = None,
  to_date: str | None = None,
) -> dict[str, Any]:
  """generateGeneralLedger: {accounts: [{account_number, account_name, opening_balance, lines: [{journal_entry_id,
  source_type, voucher_series, voucher_number, date, description, debit, credit}]}]} of a fiscal period, the opening
  balance (debit minus credit) apart from the lines."""
  raise PortStub("src/lib/reports/general-ledger.ts:generateGeneralLedger")
