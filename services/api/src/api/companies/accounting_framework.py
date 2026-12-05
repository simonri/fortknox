"""The K2/K3 framework a räkenskapsår is prepared under (BFNAR 2012:4): the fiscal-year listing and the "year running
today" rule of src/lib/company/accounting-framework.ts, ported early by tenancy.delta.01 for the framework change,
and the settings list (listFiscalYearFrameworks, companyDefaultFramework), ported early by tenancy.delta.03 for
GET /company/accounting-framework. The per-year readers of the same file (resolveAccountingFramework and its kin)
come with tenancy.api.05.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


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
type AccountingFrameworkSource = Literal["company_default", "annual_report", "previous_year", "election", "company_fallback"]


def _as_framework(value: Any) -> AccountingFramework | None:
  return value if value in ("k2", "k3") else None


async def company_default_framework(session: AsyncSession, company_id: UUID) -> AccountingFramework:
  """The company default: the framework of the latest year, used for a year with no row. The column is NOT NULL
  DEFAULT 'k2'; a missing company reads as K2, as every reader did before the per-year value existed."""
  value = (await session.execute(text("SELECT accounting_framework FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  return _as_framework(value) or "k2"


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
