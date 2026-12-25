"""Asset register accounts against the company's own chart of accounts (src/lib/bokslut/assets/asset-chart-accounts.ts).

The register stores its BAS triple as plain text and creating an asset posts no voucher: depreciation only posts on the
accumulated and expense accounts, and the asset account itself is first posted at disposal. Without these rules a row
could sit on an account the chart does not have, for good.

The category default follows the company's chart: when the BAS 2026 default is not active there, an earlier asset of the
same category whose three accounts are all active wins (a company still on the pre-2026 datorkonton keeps using them).
Otherwise the BAS 2026 default stands.
"""

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import is_standard_bas_account
from api.closing import repository


async def _chart_state(session: AsyncSession, company_id: UUID, numbers: Sequence[str]) -> dict[str, bool]:
  """account number: is it active, for the numbers present in the chart."""
  try:
    return await repository.chart_account_states(session, company_id, numbers)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load chart of accounts for company {company_id}: {error}") from error


def _all_active(state: Mapping[str, bool], triple: Mapping[str, str]) -> bool:
  return all(state.get(number) is True for number in triple.values())


async def chart_aware_default_accounts(session: AsyncSession, company_id: UUID, category: str, defaults: dict[str, str]) -> dict[str, str]:
  """The category default for this company, {asset, accumulated, expense}. The intangible category is left alone: its
  default is framework-driven and the K2 gate is judged on it."""
  if category == "immaterial":
    return defaults
  try:
    earlier = await repository.open_asset_account_triples(session, company_id, category)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load earlier assets for company {company_id}: {error}") from error
  state = await _chart_state(session, company_id, [*defaults.values(), *(number for triple in earlier for number in triple.values())])
  if _all_active(state, defaults):
    return defaults
  return next((triple for triple in earlier if _all_active(state, triple)), defaults)


async def unusable_asset_accounts(session: AsyncSession, company_id: UUID, numbers: Sequence[str]) -> list[str]:
  """Accounts that cannot be used as they stand: inactive in the chart, or missing and not a standard BAS account the
  backfill could add. Read only, for the staging and dry-run gates."""
  state = await _chart_state(session, company_id, numbers)
  return [number for number in dict.fromkeys(numbers) if not state.get(number, is_standard_bas_account(number))]
