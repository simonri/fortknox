"""Skatteverket's period format (src/lib/skatteverket/format.ts). formatRedovisare is api.skatteverket.service's."""

from typing import Literal

type VatPeriodType = Literal["monthly", "quarterly", "yearly"]


def format_redovisningsperiod(period_type: VatPeriodType, year: int, period: int, fiscal_year_end: tuple[int, int] | None = None) -> str:
  """Period parameters as Skatteverket's YYYYMM of the period's last month: monthly 3 and quarterly 1 of 2025 are both 202503.

  Annual VAT is reported per räkenskapsår (SFL 26 kap 10-11 §§), so a broken fiscal year ends in its own month: callers that
  know it pass `fiscal_year_end` (year, month). Without it a year ends in December."""
  if period_type == "yearly" and fiscal_year_end:
    return f"{fiscal_year_end[0]}{fiscal_year_end[1]:02d}"
  last_month = {"monthly": period, "quarterly": period * 3, "yearly": 12}[period_type]
  return f"{year}{last_month:02d}"
