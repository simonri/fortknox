"""The SIE file rendered from WINT's ledger against Accounted's (docs/port/tools/parity/record_import_export_wint_sie.py)."""

import asyncio
from typing import Any

from api.migration_providers.wint_sie_builder import (
  WintSieFile,
  WintSieYear,
  build_wint_sie_file,
  derive_ib_by_year,
  map_wint_account_for_sie,
  map_wint_voucher_for_sie,
)


def _year(year: int) -> WintSieYear:
  return WintSieYear(year, f"{year}-01-01", f"{year}-12-31")


async def _render_years(
  raw_accounts: list[dict[str, Any]], raw_vouchers: dict[str, list[dict[str, Any]]], anchor: int, wanted: list[int], org: str | None
) -> list[str | None]:
  accounts = [map_wint_account_for_sie(raw) for raw in raw_accounts]
  vouchers = {int(year): [map_wint_voucher_for_sie(raw) for raw in rows] for year, rows in raw_vouchers.items()}
  ib_by_year = derive_ib_by_year(anchor, {account.account_number: account.ib for account in accounts if account.ib}, vouchers, wanted)
  return [
    None
    if year not in ib_by_year
    else await build_wint_sie_file(
      WintSieFile(
        company_name='Bolaget "Å" \\ AB',
        org_number=org,
        program_version="1.0",
        generated_date="2026-08-06",
        year=_year(year),
        previous_year=_year(year - 1) if year - 1 in wanted else None,
        accounts=accounts,
        vouchers=vouchers.get(year, []),
        ib_by_account=ib_by_year[year],
      )
    )
    for year in wanted
  ]


def test_render_wint_sie(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda *args: asyncio.run(_render_years(*args)), parity_fixture("import_export/render_wint_sie.expected.json.gz"))
