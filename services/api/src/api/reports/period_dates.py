"""src/lib/reports/period-dates.ts (reports.api.06): formatPeriodLabel, ported ahead for the unexplained VAT check; the
rest is reports'."""

from typing import Literal

type PeriodType = Literal["monthly", "quarterly", "yearly"]

SWEDISH_MONTHS = ("Januari", "Februari", "Mars", "April", "Maj", "Juni", "Juli", "Augusti", "September", "Oktober", "November", "December")


def format_period_label(period_type: PeriodType, year: int, period: int) -> str:
  """formatPeriodLabel: "Mars 2026", "Kvartal 1 2026", "Helår 2026"."""
  if period_type == "monthly":
    return f"{SWEDISH_MONTHS[period - 1]} {year}"
  if period_type == "quarterly":
    return f"Kvartal {period} {year}"
  return f"Helår {year}"
