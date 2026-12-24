"""The AGI redovisningsperiod of a salary run (port of src/lib/deadlines/agi-reporting-period.ts).

Defined here so the AGI period check payments runs can read it without importing payroll; payroll reads it from
api.salary.agi.reporting_period.

The declaration is filed for the calendar month the pay was PAID OUT (kontantprincipen, SFL 26 kap.), not the month
the work was done: payment_date decides, period_year/period_month (the earned month) is the fallback for a missing or
unparseable payment_date."""

import re
from dataclasses import dataclass
from typing import Any

_ISO_YEAR_MONTH = re.compile(r"^(\d{4})-(\d{2})", re.ASCII)


@dataclass(frozen=True, slots=True)
class AgiReportingPeriod:
  period_year: int
  period_month: int


def agi_reporting_period(run: dict[str, Any]) -> AgiReportingPeriod:
  payment_date = run.get("payment_date")
  match = _ISO_YEAR_MONTH.match(payment_date) if isinstance(payment_date, str) else None
  if match:
    year, month = int(match[1]), int(match[2])
    if 1 <= month <= 12:
      return AgiReportingPeriod(year, month)
  return AgiReportingPeriod(run["period_year"], run["period_month"])


def agi_period_differs_from_run_period(run: dict[str, Any]) -> bool:
  period = agi_reporting_period(run)
  return period.period_year != run["period_year"] or period.period_month != run["period_month"]


def format_agi_period_compact(period: AgiReportingPeriod) -> str:
  """ "202609": Skatteverket's AGI endpoints and the settings keys."""
  return f"{period.period_year}{period.period_month:02d}"


def format_agi_period_dashed(period: AgiReportingPeriod) -> str:
  """ "2026-09": the tax-payment routes and user-facing copy."""
  return f"{period.period_year}-{period.period_month:02d}"
