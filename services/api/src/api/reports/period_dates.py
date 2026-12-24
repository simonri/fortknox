"""src/lib/reports/period-dates.ts (reports.api.06): formatPeriodLabel, ported ahead for the unexplained VAT check; the
rest is reports'."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.common.port_stub import PortStub

type PeriodType = Literal["monthly", "quarterly", "yearly"]

SWEDISH_MONTHS = ("Januari", "Februari", "Mars", "April", "Maj", "Juni", "Juli", "Augusti", "September", "Oktober", "November", "December")


def format_period_label(period_type: PeriodType, year: int, period: int) -> str:
  """formatPeriodLabel: "Mars 2026", "Kvartal 1 2026", "Helår 2026"."""
  if period_type == "monthly":
    return f"{SWEDISH_MONTHS[period - 1]} {year}"
  if period_type == "quarterly":
    return f"Kvartal {period} {year}"
  return f"Helår {year}"


def fiscal_period_for_vat_year[P: Mapping[str, Any]](periods: Sequence[P], year: int, today: str) -> P | None:
  """fiscalPeriodForVatYear: the räkenskapsår a yearly VAT period names: of the fiscal periods ({period_start,
  period_end}, ISO dates) that have started by `today`, the one that ends in `year`, the later one when an omläggning
  ends two in the same year; None when there is none. Stub (PLAN 4.10) for vat.api.01 (period-selection-filed.test.ts)."""
  raise PortStub("src/lib/reports/period-dates.ts:fiscalPeriodForVatYear")
