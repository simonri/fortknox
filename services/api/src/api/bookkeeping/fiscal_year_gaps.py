"""Missing räkenskapsår between the ones a company has (port of lib/bookkeeping/fiscal-year-gaps.ts,
bookkeeping.api.05).

SIE exports carry one year per file, so a migration that imported 2024 and let the app create 2026 leaves 2025 absent:
balances stop rolling, the 2026 IB is empty, and nothing said so until a bokslut failed on continuity. Pure and
UTC-only, shared by the readiness warnings, the import result screen and the checklist (the web copy is
apps/web/src/lib/bookkeeping/fiscal-year-gaps.ts).
"""

from datetime import date, timedelta
from typing import Any, TypedDict


class FiscalYearGap(TypedDict):
  after: dict[str, Any]  # the period before the hole
  before: dict[str, Any]  # the period after the hole
  missing_from: str  # first missing day (inclusive)
  missing_to: str  # last missing day (inclusive)


def _shift_iso_date(iso_date: str, days: int) -> str:
  return (date.fromisoformat(iso_date) + timedelta(days=days)).isoformat()


def find_fiscal_year_gaps(periods: list[dict[str, Any]]) -> list[FiscalYearGap]:
  """Every hole between consecutive periods (id, name, period_start, period_end), oldest first. Overlaps are not
  gaps and are ignored."""
  # localeCompare on ISO dates orders as the plain string compare does.
  ordered = sorted(periods, key=lambda p: p["period_start"])
  gaps: list[FiscalYearGap] = []
  for after, before in zip(ordered, ordered[1:], strict=False):
    expected_start = _shift_iso_date(after["period_end"], 1)
    if before["period_start"] > expected_start:
      gaps.append({"after": after, "before": before, "missing_from": expected_start, "missing_to": _shift_iso_date(before["period_start"], -1)})
  return gaps


def describe_fiscal_year_gap(gap: FiscalYearGap) -> str:
  """Swedish, user-facing: "Räkenskapsår saknas: 2025-01-01 till 2025-12-31 (mellan Räkenskapsår 2024 och
  Räkenskapsår 2026). ..."."""
  return (
    f"Räkenskapsår saknas: {gap['missing_from']} till {gap['missing_to']} (mellan {gap['after']['name']} och {gap['before']['name']}). "
    + "Importera eller skapa det innan bokslutet, annars rullar inga balanser fram."
  )
