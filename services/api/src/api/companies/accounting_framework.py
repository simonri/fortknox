"""The K2/K3 framework a räkenskapsår is prepared under (BFNAR 2012:4; port of src/lib/company/accounting-framework.ts).

The framework is stored per fiscal year in `fiscal_period_frameworks`: one row per year, written when the year is
created (it follows the year before, else the company default) and by set_fiscal_period_framework
(api.companies.accounting_framework_change). `companies.accounting_framework` is only the default for the next new
year; reading it for a given year is the bug this module replaces, because a switch then rewrote every earlier year's
årsredovisning.

Every reader asks here:
  - resolve_accounting_framework(session, company_id, fiscal_period_id): the framework of one year (the
    årsredovisning, the year-end, INK2, iXBRL);
  - resolve_current_accounting_framework(session, company_id): the framework of the year running today (asset
    defaults, settings, anything without a year of its own);
  - get_fiscal_period_framework: the row with its source and the K3 to K2 switch reasons, for the switch note and the
    first-K3-year check.

A missing row (a year created before the migration ran in that database) falls back to the company default, which is
what every reader used before. A read error raises: a guessed framework would build the wrong document.

The fiscal-year listing and the "year running today" rule were ported early by tenancy.delta.01, the settings list by
tenancy.delta.03, the per-year readers by tenancy.api.05.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm


@dataclass(frozen=True, slots=True)
class FiscalYearRef:
  id: UUID
  name: str
  period_start: str
  period_end: str
  is_closed: bool
  locked_at: str | None


def _dates(year: Any) -> tuple[str, str]:
  # A FiscalYearRef, or a listed year (list_fiscal_year_frameworks) as a dict.
  return (year["period_start"], year["period_end"]) if isinstance(year, dict) else (year.period_start, year.period_end)


def pick_current_fiscal_year[Y](years: list[Y], today_iso: str) -> Y | None:
  """The year a framework change made without naming one applies to: the year running on `today_iso`, else the
  latest year that has started, else the earliest one. None when the company has no fiscal years."""
  if not years:
    return None
  ordered = sorted(years, key=lambda y: _dates(y)[0])
  running = next((y for y in ordered if _dates(y)[0] <= today_iso <= _dates(y)[1]), None)
  if running is not None:
    return running
  started = [y for y in ordered if _dates(y)[0] <= today_iso]
  return started[-1] if started else ordered[0]


def _iso(value: date | str) -> str:
  return value.isoformat() if isinstance(value, date) else value


async def list_fiscal_years(session: AsyncSession, company_id: UUID) -> list[FiscalYearRef]:
  """The company's fiscal years, oldest first."""
  rows = (
    await session.execute(
      text("SELECT id, name, period_start, period_end, is_closed, locked_at FROM fiscal_periods WHERE company_id = :c ORDER BY period_start ASC"),
      {"c": company_id},
    )
  ).all()
  return [
    FiscalYearRef(
      id=r.id,
      name=r.name,
      period_start=_iso(r.period_start),
      period_end=_iso(r.period_end),
      is_closed=bool(r.is_closed),
      locked_at=r.locked_at.isoformat() if r.locked_at else None,
    )
    for r in rows
  ]


type AccountingFramework = Literal["k2", "k3"]
# How reliable a stored framework is:
#   - company_default: copied from the company setting (the backfill for a year without a locked årsredovisning, a
#     year created with no previous year, or one that followed a year that was itself a default). What the product
#     used for the year, not proof of the framework its årsredovisning was prepared under.
#   - annual_report: the framework of the year's locked årsredovisning version (the backfill): what the year was
#     prepared under.
#   - previous_year: followed a previous year whose value was reliable, when the year was created, or by a cascade
#     from an election on an earlier year.
#   - election: chosen for this year.
#   - company_fallback: no row exists; the company setting stands in.
type AccountingFrameworkSource = Literal["company_default", "annual_report", "previous_year", "election", "company_fallback"]


def is_reliable_framework_source(source: AccountingFrameworkSource | None) -> bool:
  """Whether a stored framework can be relied on as the one the year's årsredovisning was prepared under. A company
  default (or the fallback) cannot: the K3 to K2 switch and the first-K3-year check ask the user then. The same rule
  as set_fiscal_period_framework."""
  return source in ("election", "annual_report", "previous_year")


def _as_framework(value: Any) -> AccountingFramework | None:
  return value if value in ("k2", "k3") else None


def _as_stated_framework(value: Any) -> AccountingFramework | Literal["none"] | None:
  return "none" if value == "none" else _as_framework(value)


@dataclass(frozen=True, slots=True)
class FiscalPeriodFramework:
  fiscal_period_id: str
  framework: AccountingFramework
  source: AccountingFrameworkSource
  # The framework the year carried before its latest election.
  previous_framework: AccountingFramework | None
  # BFNAR 2012:4 punkt 3: the reasons for a switch from K3 to K2 (K2 years only).
  change_reason: str | None
  previously_applied_k2: bool | None
  special_reasons_confirmed: bool | None
  # The previous årsredovisning's framework as the user stated it at the election, when no reliable record existed.
  stated_previous_year_framework: AccountingFramework | Literal["none"] | None
  decided_at: str | None


async def company_default_framework(session: AsyncSession, company_id: UUID) -> AccountingFramework:
  """The company default: the framework of the latest year, used for a year with no row. The column is NOT NULL
  DEFAULT 'k2'; a missing company reads as K2, as every reader did before the per-year value existed."""
  value = (await session.execute(text("SELECT accounting_framework FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  return _as_framework(value) or "k2"


async def get_fiscal_period_framework(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> FiscalPeriodFramework:
  """The stored row for one fiscal year, or the company default when there is none."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("""
            SELECT framework, source, previous_framework, change_reason, previously_applied_k2, special_reasons_confirmed,
                   stated_previous_year_framework, decided_at
            FROM fiscal_period_frameworks
            WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)
          """),
          {"c": str(company_id), "p": str(fiscal_period_id)},
        )
      ).one_or_none()
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load the fiscal year's accounting framework: {error}") from error
  framework = _as_framework(row.framework if row is not None else None)
  if row is not None and framework:
    return FiscalPeriodFramework(
      fiscal_period_id=str(fiscal_period_id),
      framework=framework,
      source=row.source or "company_default",
      previous_framework=_as_framework(row.previous_framework),
      change_reason=row.change_reason if isinstance(row.change_reason, str) else None,
      previously_applied_k2=row.previously_applied_k2 if isinstance(row.previously_applied_k2, bool) else None,
      special_reasons_confirmed=row.special_reasons_confirmed if isinstance(row.special_reasons_confirmed, bool) else None,
      stated_previous_year_framework=_as_stated_framework(row.stated_previous_year_framework),
      decided_at=row.decided_at.isoformat() if row.decided_at is not None else None,
    )
  return FiscalPeriodFramework(
    fiscal_period_id=str(fiscal_period_id),
    framework=await company_default_framework(session, UUID(str(company_id))),
    source="company_fallback",
    previous_framework=None,
    change_reason=None,
    previously_applied_k2=None,
    special_reasons_confirmed=None,
    stated_previous_year_framework=None,
    decided_at=None,
  )


async def resolve_accounting_framework(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> AccountingFramework:
  """The framework one räkenskapsår is prepared under."""
  return (await get_fiscal_period_framework(session, company_id, fiscal_period_id)).framework


async def resolve_current_accounting_framework(session: AsyncSession, company_id: UUID | str, today_iso: str | None = None) -> AccountingFramework:
  """The framework of the year running today (or `today_iso`), for readers with no year of their own. With no fiscal
  years the company default."""
  company = UUID(str(company_id))
  year = pick_current_fiscal_year(await list_fiscal_years(session, company), today_iso or today_iso_stockholm())
  if year is None:
    return await company_default_framework(session, company)
  return await resolve_accounting_framework(session, company, year.id)


@dataclass(frozen=True, slots=True)
class PreviousYearFramework:
  # The adjacent previous year (ends the day before this one starts), if Fortknox holds it.
  fiscal_period_id: str | None
  framework: AccountingFramework | None
  source: AccountingFrameworkSource | None
  # True when the stored value can be relied on as the framework that year was prepared under: an election, its locked
  # årsredovisning, or a year that followed a reliable year (is_reliable_framework_source). A company default is not.
  reliable: bool


async def previous_year_framework_of(session: AsyncSession, company_id: UUID | str, previous_id: UUID | str | None) -> PreviousYearFramework:
  """The framework record of a known previous year (a caller that already picked the adjacent year, build-data.ts),
  None fields without one."""
  if not previous_id:
    return PreviousYearFramework(fiscal_period_id=None, framework=None, source=None, reliable=False)
  row = await get_fiscal_period_framework(session, company_id, previous_id)
  return PreviousYearFramework(fiscal_period_id=str(previous_id), framework=row.framework, source=row.source, reliable=is_reliable_framework_source(row.source))


async def framework_on_date(session: AsyncSession, company_id: UUID | str, day: str | None) -> AccountingFramework:
  """The framework of the fiscal year a day falls in, for an action that belongs to a day rather than a year: an asset
  registered as acquired on it (K3 components, own development, the Ej K2 accounts). A day outside every fiscal year
  reads the year running today (resolve_current_accounting_framework). The SQL side reads the same rule through
  public.fiscal_framework_on."""
  if day:
    try:
      async with session.begin_nested():
        period_id = (
          await session.execute(
            text("""
              SELECT id FROM fiscal_periods
              WHERE company_id = CAST(:c AS uuid)
                AND period_start <= CAST(CAST(:d AS text) AS date) AND period_end >= CAST(CAST(:d AS text) AS date)
              ORDER BY period_start ASC LIMIT 1
            """),
            {"c": str(company_id), "d": day},
          )
        ).scalar_one_or_none()
    except SQLAlchemyError as error:
      raise RuntimeError(f"Kunde inte läsa räkenskapsåret: {error}") from error
    if period_id is not None:
      return await resolve_accounting_framework(session, company_id, period_id)
  return await resolve_current_accounting_framework(session, company_id)


async def list_fiscal_year_frameworks(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every fiscal year with its framework, oldest first (the settings list). A year with no framework row reads the
  company default, with source 'company_fallback'."""
  years = await list_fiscal_years(session, company_id)
  rows = (
    await session.execute(
      text("SELECT fiscal_period_id, framework, source, change_reason FROM fiscal_period_frameworks WHERE company_id = :c"),
      {"c": company_id},
    )
  ).all()
  fallback = await company_default_framework(session, company_id)
  by_period = {r.fiscal_period_id: r for r in rows}
  listed: list[dict[str, Any]] = []
  for year in years:
    row = by_period.get(year.id)
    framework = _as_framework(row.framework if row is not None else None)
    listed.append(
      {
        "id": str(year.id),
        "name": year.name,
        "period_start": year.period_start,
        "period_end": year.period_end,
        "is_closed": year.is_closed,
        "locked_at": year.locked_at,
        "framework": framework or fallback,
        "source": row.source if framework and row is not None else "company_fallback",
        "change_reason": (row.change_reason if row is not None else None) if framework else None,
      }
    )
  return listed
