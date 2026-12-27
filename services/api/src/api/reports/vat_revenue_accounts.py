"""The momsdeklaration's reading of the company's chart (src/lib/reports/vat-revenue-accounts.ts).

Stubs (PLAN 4.10): reports.api.09 ports the file. Needed by bookkeeping.delta.16 (test_vat_entries.py) and
invoicing.delta.07 (article_type_revenue_account.py).
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# Class 3 accounts ruta 05 never reads. Owner value stub (RULINGS 1) for closing.api.16's contract_revenue.py.
RUTA_05_EXCLUDED_ACCOUNTS = frozenset({"3211", "3212", "3220", "3913"})


async def fetch_dynamic_vat_accounts(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """fetchDynamicVatAccounts: DynamicVatAccounts under its TS keys (explicitAccounts, rcBasisRateByAccount, ...);
  explicit account treatments win, accounts without one keep the BAS fallback."""
  raise PortStub("src/lib/reports/vat-revenue-accounts.ts:fetchDynamicVatAccounts")


def resolve_effective_vat_rate(row: Mapping[str, Any]) -> float | None:
  """resolveEffectiveVatRate: the VAT rate (0.25, 0.12, 0.06, 0 or None) the momsdeklaration reads a chart row
  ({account_number, account_name, account_class?, default_vat_rate, default_vat_treatment}) at: an explicit momssats, then
  the configured treatment's rate, then number and name inference on class 3."""
  raise PortStub("src/lib/reports/vat-revenue-accounts.ts:resolveEffectiveVatRate")


def infer_domestic_sales_rate(account_number: str, account_name: str) -> float | None:
  """inferDomesticSalesRate: the rate of a BAS 30x1-30x3 account whose name states the same rate, vetoed by
  api.vat.account_vat_treatment.NOT_DOMESTIC_SALE. Needed by vat.api.01 (tests/vat/test_account_vat_treatment.py)."""
  raise PortStub("src/lib/reports/vat-revenue-accounts.ts:inferDomesticSalesRate")


def resolve_revenue_declaration_box(row: Mapping[str, Any]) -> str | None:
  """resolveRevenueDeclarationBox: the momsdeklaration box a class 3 account's sales land in (its configured treatment's, else the
  static BAS box, else ruta 05 for a taxable Swedish rate, configured or inferred), None when the declaration does not read the
  account. `row` holds account_number, account_name, account_class, default_vat_rate, default_vat_treatment and vat_box."""
  raise PortStub("src/lib/reports/vat-revenue-accounts.ts:resolveRevenueDeclarationBox")
