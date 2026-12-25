"""The dates and label of a momsperiod (src/lib/reports/period-dates.ts)."""

from calendar import monthrange
from collections.abc import Mapping, Sequence
from typing import Any, Literal

type PeriodType = Literal["monthly", "quarterly", "yearly"]

SWEDISH_MONTHS = ("Januari", "Februari", "Mars", "April", "Maj", "Juni", "Juli", "Augusti", "September", "Oktober", "November", "December")


def format_period_label(period_type: PeriodType, year: int, period: int) -> str:
  """formatPeriodLabel: "Mars 2026", "Kvartal 1 2026", "Helår 2026"."""
  if period_type == "monthly":
    return f"{SWEDISH_MONTHS[period - 1]} {year}"
  if period_type == "quarterly":
    return f"Kvartal {period} {year}"
  return f"Helår {year}"


def calculate_period_dates(period_type: PeriodType, year: int, period: int) -> tuple[str, str]:
  """calculatePeriodDates: the first and last day of a calendar month (1-12), quarter (1-4) or year (period 1)."""
  first, last = {"monthly": (period, period), "quarterly": ((period - 1) * 3 + 1, period * 3)}.get(period_type, (1, 12))
  return f"{year}-{first:02d}-01", f"{year}-{last:02d}-{monthrange(year, last)[1]:02d}"


def fiscal_period_for_vat_year[P: Mapping[str, Any]](periods: Sequence[P], year: int, today: str) -> P | None:
  """fiscalPeriodForVatYear: the räkenskapsår a yearly VAT period names: of the fiscal periods ({period_start,
  period_end}, ISO dates) that have started by `today`, the one that ends in `year`, the later one when an omläggning
  ends two in the same year; None when there is none."""
  started = [p for p in periods if p["period_end"].startswith(f"{year}-") and p["period_start"] <= today]
  return max(started, key=lambda p: p["period_end"], default=None)
