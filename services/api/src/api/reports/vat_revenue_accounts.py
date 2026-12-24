"""The momsdeklaration's reading of the company's chart (src/lib/reports/vat-revenue-accounts.ts).

Stub (PLAN 4.10): reports.api.09 ports the file. Needed by bookkeeping.delta.16 (test_vat_entries.py).
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def fetch_dynamic_vat_accounts(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """fetchDynamicVatAccounts: DynamicVatAccounts under its TS keys (explicitAccounts, rcBasisRateByAccount, ...);
  explicit account treatments win, accounts without one keep the BAS fallback."""
  raise PortStub("src/lib/reports/vat-revenue-accounts.ts:fetchDynamicVatAccounts")


def infer_domestic_sales_rate(account_number: str, account_name: str) -> float | None:
  """inferDomesticSalesRate: the rate of a BAS 30x1-30x3 account whose name states the same rate, vetoed by
  api.vat.account_vat_treatment.NOT_DOMESTIC_SALE. Needed by vat.api.01 (tests/vat/test_account_vat_treatment.py)."""
  raise PortStub("src/lib/reports/vat-revenue-accounts.ts:inferDomesticSalesRate")
