"""SIE over the provider's API (port of src/extensions/general/arcim-migration/lib/sie-fetcher.ts), for the preview (the
default selection) and /sie-data (the years the user ticked). A provider that exports its ledger as SIE saves the user
from uploading a file; what comes back is the raw content per fiscal year, and everything after it is the same for every
provider."""

import base64
import binascii
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, NotRequired, Protocol, TypedDict

from api.auth.dates import js_date_parse
from api.common.dates import stockholm_year_month, today_iso_stockholm
from api.common.logger import create_logger
from api.migration_providers.bjornlunden_client import BjornLundenClient
from api.migration_providers.briox_client import BrioxClient
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.provider_errors import ProviderRefusalReason, classify_provider_error, provider_refusal_reason
from api.migration_providers.wint_client import WintClient
from api.migration_providers.wint_sie_builder import (
  WintSieAccount,
  WintSieFile,
  WintSieVoucher,
  WintSieYear,
  build_wint_sie_file,
  derive_ib_by_year,
  map_wint_account_for_sie,
  map_wint_voucher_for_sie,
)
from api.sie.sie_encoding import decode_sie, detect_sie_encoding

log = create_logger("extensions/arcim-migration/sie-fetcher")

_fortnox_client: Final = FortnoxClient()
_briox_client: Final = BrioxClient()
_bjorn_lunden_client: Final = BjornLundenClient()
_wint_client: Final = WintClient()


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


@dataclass(frozen=True, slots=True)
class _FiscalYear:
  id: Any
  year: int | None
  """The start year, which the whole import knows a fiscal year by. None for a date no one can read."""
  from_date: str | None
  to_date: str | None


def _start_year(day: Any) -> int | None:
  at = js_date_parse(day) if isinstance(day, str) else None
  return None if at is None else datetime.fromtimestamp(at / 1000, UTC).year


def _fiscal_year(year_id: Any, from_date: Any, to_date: Any) -> _FiscalYear:
  return _FiscalYear(year_id, _start_year(from_date), from_date if isinstance(from_date, str) else None, to_date if isinstance(to_date, str) else None)


class _SieFetcher(Protocol):
  async def list_years(self) -> list[_FiscalYear]: ...

  async def fetch_sie(self, year: _FiscalYear) -> str: ...


def _decoded(data: bytes) -> str:
  return decode_sie(data, detect_sie_encoding(data))


@dataclass(frozen=True, slots=True)
class _FortnoxFetcher:
  access_token: str

  async def list_years(self) -> list[_FiscalYear]:
    response = await _fortnox_client.get(self.access_token, "/financialyears")
    return [_fiscal_year(year.get("Id"), year.get("FromDate"), year.get("ToDate")) for year in response.get("FinancialYears") or ()]

  async def fetch_sie(self, year: _FiscalYear) -> str:
    # UTF-8 as a rule, but some variants of the endpoint answer CP437, so the bytes are read.
    return _decoded(await _fortnox_client.get_bytes(self.access_token, f"/sie/4?financialyear={year.id}"))


@dataclass(frozen=True, slots=True)
class _BrioxFetcher:
  access_token: str

  async def list_years(self) -> list[_FiscalYear]:
    years = await _briox_client.list_financial_years(self.access_token)
    return [_fiscal_year(year["id"], year.get("fromdate"), year.get("todate")) for year in years]

  async def fetch_sie(self, year: _FiscalYear) -> str:
    return _decoded(await _briox_client.get_bytes(self.access_token, f"/sie/{year.id}/4"))


@dataclass(frozen=True, slots=True)
class _BjornLundenFetcher:
  access_token: str
  user_key: str

  async def list_years(self) -> list[_FiscalYear]:
    years = await _bjorn_lunden_client.list_financial_years(self.access_token, self.user_key)
    return [_fiscal_year(year.get("id") or year.get("entityId"), year.get("fromDate"), year.get("toDate")) for year in years]

  async def fetch_sie(self, year: _FiscalYear) -> str:
    # The export goes by dates, not by the year's id.
    path = f"/sie/export/{year.from_date}/{year.to_date}"
    return _decode_raw_or_base64(await _bjorn_lunden_client.get_bytes(self.access_token, self.user_key, path))


def _decode_raw_or_base64(data: bytes) -> str:
  """Björn Lundén's swagger declares a base64 string and the live API sends the file's own bytes: both are read. Content
  that is neither is returned as it is, for the parser to say what is wrong with it."""
  direct = _decoded(data)
  if _looks_like_sie(direct):
    return direct
  candidate = re.sub(r"\s", "", direct.strip().removeprefix('"').removesuffix('"'))
  if re.fullmatch(r"[A-Za-z0-9+/=]+", candidate):
    try:
      decoded = _decoded(base64.b64decode(candidate + "=" * (-len(candidate) % 4)))
    except binascii.Error:
      return direct
    if _looks_like_sie(decoded):
      return decoded
  return direct


def _looks_like_sie(content: str) -> bool:
  return content.lstrip().startswith("#")


@dataclass(frozen=True, slots=True)
class _WintLedger:
  company_name: str
  org_number: str | None
  accounts: list[WintSieAccount]
  all_years: list[WintSieYear]
  years: list[WintSieYear]
  """Those selected, which are rendered."""
  vouchers_by_year: dict[int, list[WintSieVoucher]]
  ib_by_year: dict[int, dict[str, Any]]
  fetch_errors: dict[int, str]


@dataclass(slots=True)
class _WintFetcher:
  """The files are rendered from vouchers. An earlier year's opening balances come from walking the vouchers back from
  those WINT states for its current year, which takes every year's vouchers at once, so they are read once per fetch."""

  access_token: str
  selected: Sequence[int]
  _ledger: _WintLedger | None = field(default=None)

  async def list_years(self) -> list[_FiscalYear]:
    return [_FiscalYear(year.id, year.year, year.start, year.end) for year in (await self._load()).all_years]

  async def fetch_sie(self, year: _FiscalYear) -> str:
    ledger = await self._load()
    rendered = next((own for own in ledger.years if own.year == year.year), None)
    if rendered is None or rendered.year is None or rendered.year not in ledger.vouchers_by_year:
      reason = ledger.fetch_errors.get(year.year or 0)
      if reason:
        raise RuntimeError(f"WINT voucher fetch failed for fiscal year {year.year}: {reason}")
      raise RuntimeError(f"WINT returned no ledger data for fiscal year {year.year}")
    if rendered.year not in ledger.ib_by_year:
      # Vouchers are missing between this year and the one whose balances are known: no file beats one whose IB and UB
      # do not meet.
      raise RuntimeError(f"Opening balances for {rendered.year} could not be derived from WINT's ledger data")
    return await build_wint_sie_file(
      WintSieFile(
        company_name=ledger.company_name,
        org_number=ledger.org_number,
        program_version="1.0",
        generated_date=today_iso_stockholm(),
        year=rendered,
        previous_year=next((own for own in ledger.years if own.year == rendered.year - 1), None),
        accounts=ledger.accounts,
        vouchers=ledger.vouchers_by_year[rendered.year],
        ib_by_account=ledger.ib_by_year[rendered.year],
      )
    )

  async def _load(self) -> _WintLedger:
    if self._ledger is None:
      self._ledger = await self._read()
    return self._ledger

  async def _read(self) -> _WintLedger:
    company = await _wint_client.get(self.access_token, "/api/Auth")
    all_years = sorted(map(_wint_year, company.get("FinancialYears") or ()), key=lambda year: year.year or 0)
    years = [year for year in all_years if year.year in self.selected]
    accounts = [
      account for raw in await _wint_client.get_paginated(self.access_token, "/api/Account") if (account := map_wint_account_for_sie(raw)).account_number
    ]

    # WINT's active year, looked for among all of them: a selection without it must not hand its balances to another
    # year. Its vouchers are read too then, so the walk has no hole; only the selected years are rendered.
    today = today_iso_stockholm()
    anchor = next((year for year in all_years if year.start <= today <= year.end), all_years[-1] if all_years else None)
    anchor_year = anchor.year if anchor else None
    wanted = [year.year for year in years if year.year is not None]
    chain = [*wanted, anchor_year] if anchor_year is not None else wanted
    # Keyed by start year, the last wins: two fiscal years can start in one calendar year, and a failed read of the one
    # that counts must not hide behind the other's vouchers.
    to_read = {year.year: year for year in all_years if chain and year.year and min(chain) <= year.year <= max(chain)}
    vouchers_by_year, fetch_errors = await self._vouchers(list(to_read.values()))
    anchor_ib = {account.account_number: account.ib for account in accounts if account.ib}
    return _WintLedger(
      company_name=company["Name"] if company.get("Name") is not None else "Okänt företag",
      org_number=company.get("Org") or None,
      accounts=accounts,
      all_years=all_years,
      years=years,
      vouchers_by_year=vouchers_by_year,
      ib_by_year={} if anchor_year is None else derive_ib_by_year(anchor_year, anchor_ib, vouchers_by_year, wanted),
      fetch_errors=fetch_errors,
    )

  async def _vouchers(self, years: Sequence[WintSieYear]) -> tuple[dict[int, list[WintSieVoucher]], dict[int, str]]:
    """A year whose vouchers cannot be read is left out, not the end of the migration: it and the years behind it fail
    when they are fetched, and those on the other side of it are still rendered."""
    vouchers: dict[int, list[WintSieVoucher]] = {}
    errors: dict[int, str] = {}
    for year in years:
      assert year.year is not None
      path = f"/api/Voucher?BookingDateStart={year.start}&BookingDateEnd={year.end}&IncludeTransactions=true"
      try:
        vouchers[year.year] = [map_wint_voucher_for_sie(raw) for raw in await _wint_client.get_paginated(self.access_token, path)]
      except Exception as error:
        log.warn(f"WINT voucher fetch failed for fiscal year {year.year}", {"reason": str(error)})
        errors[year.year] = str(error)
    return vouchers, errors


def _wint_year(raw: Mapping[str, Any]) -> WintSieYear:
  start, end = raw.get("Start") or "", raw.get("End") or ""
  return WintSieYear(id=raw.get("Id"), year=_start_year(start[:10]), start=start[:10], end=end[:10])


def _fetcher(provider: str, access_token: str, provider_company_id: str | None, selected: Sequence[int]) -> _SieFetcher:
  match provider:
    case "fortnox":
      return _FortnoxFetcher(access_token)
    case "briox":
      return _BrioxFetcher(access_token)
    case "wint":
      return _WintFetcher(access_token, selected)
    case "bjornlunden":
      if not provider_company_id:
        raise ValueError("Björn Lundén requires a company User-Key: reconnect the provider")
      return _BjornLundenFetcher(access_token, provider_company_id)
  raise ValueError(f"Provider {provider} does not support SIE over API")


async def fetch_provider_sie_files(
  provider: str, access_token: str, provider_company_id: str | None, *, years: list[int] | None = None, latest_only: bool = False
) -> ProviderSieFetchResult:
  """SIE type 4 exports, one file per selected fiscal year (the default window without `years`), oldest first. Raises
  FiscalYearSelectionError for a year the source does not have. A year whose export fails does not stop the others."""
  default_years = get_allowed_fiscal_years()
  selected = default_years if years is None else years
  fetcher = _fetcher(provider, access_token, provider_company_id, selected)
  source = sorted(await fetcher.list_years(), key=lambda year: (year.year or 0, year.from_date or ""))
  if years is not None:
    known = {year.year for year in source}
    if unknown := [year for year in years if year not in known]:
      raise FiscalYearSelectionError(unknown)

  def described(year: _FiscalYear) -> dict[str, Any]:
    return {"year": year.year, "fromDate": year.from_date, "toDate": year.to_date, "inDefaultSelection": year.year in default_years}

  to_fetch = [year for year in source if year.year in selected]
  files: list[dict[str, Any]] = []
  failed: list[dict[str, Any]] = []
  for year in to_fetch[-1:] if latest_only else to_fetch:
    try:
      content = await fetcher.fetch_sie(year)
    except Exception as error:
      # The year list just came back on this token, so a 403 on the export is a closed ledger, not a dead connection.
      failure = classify_sie_fetch_failure(error, grant_proven=True)
      log.warn(f"Failed to fetch SIE for {provider} fiscal year {year.year} (id {year.id})", {"reason": str(error), "code": failure["code"]})
      failed.append({"year": year.year, "error": str(error), **failure})
      continue
    if content:
      files.append({"fiscalYear": year.year, "rawContent": content})
    else:
      failed.append({"year": year.year, "error": "Provider returned an empty SIE export", "code": "PROVIDER_SIE_FETCH_FAILED"})
  return {
    "files": files,
    "sourceYears": [described(year) for year in source],
    "failedYears": failed,
    "omittedYears": [described(year) for year in source if year.year not in selected],
  }
