"""Pre-validation of chart accounts for API routes (port of src/lib/bookkeeping/account-validation.ts).

find_missing_active_accounts mirrors the engine's resolveAccountIds, so a route catches the same condition
(AccountsNotInChartError) before any DB writes happen. A chart-of-accounts read failure is real infrastructure
trouble and surfaces (raises) rather than being masked as "account missing".
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from api.accounts.bas_reference import get_bas_reference

_NUMBERS = bindparam("numbers", type_=ARRAY(Text()))
_ACTIVE = text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND is_active = true AND account_number = ANY(:numbers)").bindparams(
  _NUMBERS
)
_ANY = text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:numbers)").bindparams(_NUMBERS)


async def find_missing_active_accounts(session: AsyncSession, company_id: UUID, account_numbers: Sequence[str]) -> list[str]:
  """The subset of `account_numbers` NOT present-and-active in the company's chart. Empty and duplicate inputs are
  normalised; first-seen order is kept."""
  unique = list(dict.fromkeys(num for num in account_numbers if num))
  if not unique:
    return []
  present = {row.account_number for row in await session.execute(_ACTIVE, {"c": company_id, "numbers": unique})}
  return [n for n in unique if n not in present]


async def find_unresolvable_accounts(session: AsyncSession, company_id: UUID, account_numbers: Sequence[str]) -> list[str]:
  """The subset the engine cannot resolve even after its on-demand backfill (account_backfill): numbers with no BAS
  2026 reference (typos, non-standard accounts) and accounts that exist in the chart but are deactivated (the
  backfill never resurrects a deliberate deactivation).

  An account simply absent from the chart but in BAS is NOT returned: the draft creation seeds it, so a route's
  pre-validation must not 400 on it. Read-only: dry-run and preview paths use the same check."""
  missing = await find_missing_active_accounts(session, company_id, account_numbers)
  if not missing:
    return []

  bas_seedable = [num for num in missing if get_bas_reference(num)]
  if not bas_seedable:
    return missing

  # A row that exists (but is inactive) blocks the backfill; a BAS number with no row at all will be seeded.
  exists_inactive = {row.account_number for row in await session.execute(_ANY, {"c": company_id, "numbers": bas_seedable})}
  return [num for num in missing if not get_bas_reference(num) or num in exists_inactive]


def collect_mapping_result_accounts(mr: Mapping[str, Any]) -> list[str]:
  """Every chart account number a MappingResult posts to: the headline debit/credit plus each vat_lines
  account_number, duplicates intact (find_missing_active_accounts dedupes)."""
  out: list[str] = []
  if mr.get("debit_account"):
    out.append(mr["debit_account"])
  if mr.get("credit_account"):
    out.append(mr["credit_account"])
  for line in mr.get("vat_lines") or []:
    if line.get("account_number"):
      out.append(line["account_number"])
  return out
