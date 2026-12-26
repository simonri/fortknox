"""SIE over the provider's API (port of src/extensions/general/arcim-migration/lib/sie-fetcher.ts, started early by
import_export.api.02: the year window, the refusal of an unknown year and the classification of a failed fetch; the
fetchers themselves are import_export.api.05's)."""

from datetime import datetime
from typing import Any, Final, NotRequired, TypedDict

from api.common.dates import stockholm_year_month
from api.common.port_stub import PortStub
from api.migration_providers.provider_errors import ProviderRefusalReason, classify_provider_error, provider_refusal_reason


class SieFetchFailure(TypedDict):
  """Why a SIE fetch failed, in the classification /sie-data answers with and the migration job records."""

  code: str
  """The classified provider code, or PROVIDER_SIE_FETCH_FAILED when nothing in the failure is provider-shaped."""
  reason: NotRequired[ProviderRefusalReason]
  """PROVIDER_RESOURCE_FORBIDDEN only: a missing licence and a missing permission are fixed differently."""


def classify_sie_fetch_failure(error: object, *, grant_proven: bool = False) -> SieFetchFailure:
  code = classify_provider_error(error, grant_proven=grant_proven)
  if not code:
    return {"code": "PROVIDER_SIE_FETCH_FAILED"}
  return {"code": code, "reason": provider_refusal_reason(error)} if code == "PROVIDER_RESOURCE_FORBIDDEN" else {"code": code}


def get_allowed_fiscal_years(now: datetime | None = None) -> list[int]:
  """The DEFAULT selection of fiscal years, keyed on start year: the current one and the two before it. A default, not a
  cap: the wizard lets the user add older years."""
  current = stockholm_year_month(now)["year"]
  return [current - 2, current - 1, current]


MAX_SELECTED_FISCAL_YEARS: Final = 6
"""The most fiscal years one import run may select: every selected year is one SIE export fetched and parsed inside the
single /sie-data request. Older years beyond it go in a second run. The preview step's picker reads it from /preview."""


class FiscalYearSelectionError(Exception):
  """An explicit selection names a year the source does not have: raised right after the year listing, before any export
  is fetched."""

  def __init__(self, unknown_years: list[int]) -> None:
    super().__init__(f"Fiscal years not found at the provider: {', '.join(map(str, unknown_years))}")
    self.unknown_years = unknown_years


class ProviderSieFetchResult(TypedDict):
  files: list[dict[str, Any]]
  """`{fiscalYear, rawContent}`, one per selected year whose export came back, oldest first."""
  sourceYears: list[dict[str, Any]]
  """Every fiscal year the source has, `{year, fromDate, toDate, inDefaultSelection}`, oldest first."""
  failedYears: list[dict[str, Any]]
  """`{year, error, code, reason?}`: the selected years whose export failed. Callers must show them: importing around a
  missing year breaks the IB/UB continuity unnoticed."""
  omittedYears: list[dict[str, Any]]
  """The source's years outside the selection, oldest first."""


async def fetch_provider_sie_files(
  provider: str, access_token: str, provider_company_id: str | None, *, years: list[int] | None = None
) -> ProviderSieFetchResult:
  """SIE type 4 exports, one file per selected fiscal year (the default window without `years`). Raises
  FiscalYearSelectionError for a year the source does not have."""
  raise PortStub("src/extensions/general/arcim-migration/lib/sie-fetcher.ts:fetchProviderSieFiles")


async def fetch_fortnox_asset_preview(access_token: str) -> dict[str, int] | None:
  """`{total, importable}` of the Fortnox asset register, None when the consent lacks the scope or licence."""
  raise PortStub("src/extensions/general/arcim-migration/lib/import-assets.ts:fetchFortnoxAssetPreview")
