"""Seed missing standard BAS accounts into a company's chart on demand (src/lib/bookkeeping/account-backfill.ts).

Stub for the bookkeeping engine (bookkeeping.api.01): ledger owns and ports this module (ledger.api.01), at this path,
replacing the stub (PLAN 4.10).
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def backfill_standard_bas_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, account_numbers: Sequence[str]) -> list[str]:
  """backfillStandardBASAccounts: seed the standard BAS accounts among `account_numbers` the company's chart lacks;
  returns the numbers seeded (non-BAS numbers and deactivated accounts are not)."""
  raise PortStub("src/lib/bookkeeping/account-backfill.ts:backfillStandardBASAccounts")
