"""Initial period selection for the VAT declaration view (src/lib/vat/period-selection.ts).

The view seeds its cadence (month/quarter/räkenskapsår) from the company's configured redovisningsperiod
(company_settings.moms_period) and its concrete period from the most recently ended one (period_defaults), the only one that
can actually be filed.

The cadence is deliberately NOT persisted across visits: a company's redovisningsperiod is fixed by its Skatteverket
registration (SFL 26 kap), so the setting has exactly one lawful value and the mount-time re-seed is the control that
self-heals a temporary in-session detour (e.g. a helårsmoms user peeking at quarterly figures). Restoring such a detour would
keep the filing pipeline open on the wrong period type.

All three cadences seed the same way. A yearly period is the räkenskapsår, keyed by the calendar year it ends in
(filing_record), so the seed needs the company's fiscal-year end month to place it.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypedDict

from api.vat.period_defaults import VatPeriodType, compare_vat_periods, current_vat_period, most_recent_ended_vat_period, next_vat_period


class VatPeriodSelection(TypedDict):
  period_type: VatPeriodType
  year: int  # Calendar year of the period; for yearly, the year the räkenskapsår ends.
  period: int  # 1-12 for monthly, 1-4 for quarterly, always 1 for yearly.


def resolve_initial_vat_period_selection(
  *,
  moms_period: VatPeriodType | None,
  over_40m: bool,
  fiscal_year_end_month: int | None = None,
  today: datetime | None = None,
  is_filed: Callable[[VatPeriodType, int, int], bool] | None = None,
) -> VatPeriodSelection:
  """resolveInitialVatPeriodSelection: the view's initial period from the company's moms_period setting: the setting's
  cadence, seeded to the most recently ended period in it.

  `is_filed` (issues #2746, #2786): when the most recently ended period is already recorded as filed (through the
  Skatteverket connection or marked by hand), the seed steps forward past every filed period, but never past the period
  running today. A quarterly filer who filed Q2 in August lands on Q3 instead of reopening a finished declaration on every
  visit until October; a helårsmoms filer who filed last räkenskapsår lands on the running one."""
  now = today if today is not None else datetime.now(UTC)
  # The quarterly fallback only shapes state that is never shown: the view gates on a missing moms_period (and on a missing
  # settings row) before rendering a declaration.
  cadence: VatPeriodType = moms_period if moms_period is not None else "quarterly"

  selected = most_recent_ended_vat_period(cadence, now, over_40m=over_40m, fiscal_year_end_month=fiscal_year_end_month)
  if is_filed is not None:
    current = current_vat_period(cadence, now, fiscal_year_end_month=fiscal_year_end_month)
    while compare_vat_periods(selected, current) < 0 and is_filed(cadence, selected["year"], selected["period"]):
      selected = next_vat_period(cadence, selected)
  return {"period_type": cadence, "year": selected["year"], "period": selected["period"]}
