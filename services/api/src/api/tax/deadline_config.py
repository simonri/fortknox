"""The räkenskapsår a yearly deadline is computed from, and the statutory day of a momsdeklaration (the parts of
src/lib/tax/deadline-config.ts the VAT filing record reads), ported ahead of tax.api.02 by vat.api.01
(docs/port/DECISIONS.md, stubs/vat.csv). tax.api.02 adds the deadline configurations and closes the rows. Pinned to the TS
by the vat/deadline_config_* parity fixtures.

A company's fiscal calendar (`settings`) is a mapping with `entity_type`, `fiscal_year_start_month` and `fiscal_years`, the
recorded fiscal periods as fiscal_year_for_deadlines gives them.
"""

import re
from calendar import monthrange
from collections.abc import Mapping, Sequence
from typing import Any, NotRequired, TypedDict

from api.bookkeeping.suggest_fiscal_period import next_fiscal_year_range
from api.common.dates import add_days_iso
from api.common.swedish_months import SWEDISH_MONTH_NAMES
from api.companies.entity_type import fiscal_year_locked_to_calendar, is_entity_type


class FiscalYearForDeadlines(TypedDict):
  start: str
  end: str
  # The company was created in this räkenskapsår and said it was its first (is_declared_first_fiscal_year_name): no year came
  # before it, kept here or elsewhere.
  declared_first: NotRequired[bool]


class DeadlineFiscalYear(TypedDict):
  end_year: int  # Calendar year the räkenskapsår ends in.
  end_month: int  # Month (1-12) it ends in, on the month's last day (BFL 3 kap.).
  start: str  # First day, YYYY-MM-DD.


class DeadlineInstance(TypedDict):
  day: int
  month: int  # 1-12 (the TS's is 0-indexed, a Date month)
  year: int
  period: str  # "2025-Q1", "2025-01", "2025"
  period_label: str  # "Q1 2025", "januari 2025"


def fiscal_year_for_deadlines(row: Mapping[str, Any]) -> FiscalYearForDeadlines:
  """fiscalYearForDeadlines: one fiscal_periods row ({name, period_start, period_end}, dates as YYYY-MM-DD) as the deadline
  schedule reads it."""
  from api.companies.company_helpers import is_declared_first_fiscal_year_name

  year: FiscalYearForDeadlines = {"start": row["period_start"], "end": row["period_end"]}
  if is_declared_first_fiscal_year_name(row["name"]):
    year["declared_first"] = True
  return year


def get_fiscal_year_label(fiscal_year_end_month: int, fiscal_year_end_year: int) -> str:
  """getFiscalYearLabel: the räkenskapsår label a yearly deadline carries as its tax_period and title, `YYYY` for a calendar
  year, `YYYY-1/YYYY` for a broken one. Keyed by the calendar year the räkenskapsår ENDS in."""
  return f"{fiscal_year_end_year}" if fiscal_year_end_month == 12 else f"{fiscal_year_end_year - 1}/{fiscal_year_end_year}"


def _bound_to_calendar_year(settings: Mapping[str, Any]) -> bool:
  entity_type = settings.get("entity_type")
  return is_entity_type(entity_type) and fiscal_year_locked_to_calendar(entity_type)


def _fiscal_year_end_month_for(settings: Mapping[str, Any]) -> int | None:
  """Month (1-12) the company's räkenskapsår ends, or None when it cannot be known. A form bound to the calendar year
  (enskild firma, BFL 3 kap 1 §) ends in December whatever fiscal_year_start_month says; every other form ends the month
  before its configured start month."""
  if _bound_to_calendar_year(settings):
    return 12
  start = settings.get("fiscal_year_start_month")
  if not isinstance(start, int) or not 1 <= start <= 12:
    return None
  return 12 if start == 1 else start - 1


_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _month_end(year: int, month: int) -> str:
  return f"{year}-{month:02d}-{monthrange(year, month)[1]:02d}"


def _twelve_month_start(end: str) -> str:
  """First day of the twelve-month räkenskapsår ending on `end`."""
  year, month = int(end[:4]), int(end[5:7])
  return f"{year}-01-01" if month == 12 else f"{year - 1}-{month + 1:02d}-01"


def _recorded_fiscal_years(settings: Mapping[str, Any]) -> list[FiscalYearForDeadlines]:
  return sorted(
    (fy for fy in settings.get("fiscal_years") or [] if _ISO_DATE.fullmatch(fy["start"]) and _ISO_DATE.fullmatch(fy["end"]) and fy["start"] <= fy["end"]),
    key=lambda fy: fy["start"],
  )


def fiscal_years_ending_in(end_years: Sequence[int], settings: Mapping[str, Any]) -> list[DeadlineFiscalYear]:
  """fiscalYearsEndingIn: the räkenskapsår ending in any of `end_years`, which is what every yearly deadline (årsstämma,
  årsredovisning, INK2/INK3, helårsmoms, fyllnadsinbetalning) is computed from:

  1. Every recorded fiscal period is a räkenskapsår, whatever its length: a first year may be shorter than twelve months or
     extended up to 18 (BFL 3 kap.), so its own end date counts, not one derived from fiscal_year_start_month.
  2. Before the first recorded period, only the year ending the day before it can exist, and only when the first one starts
     on the 1st. A räkenskapsår starts mid-month only when bokföringsskyldigheten begins (BFL 3 kap. 1 and 3 §§), so a first
     period starting mid-month has no predecessor. One starting on the 1st may follow years kept elsewhere; that year's
     obligations are real and stay, unless the company declared the period its first räkenskapsår (declared_first).
  3. Where nothing is recorded after a recorded year, the next years chain from it (next_fiscal_year_range): the years not
     created yet, and a gap between two recorded years. One that would run into a recorded period never existed. A year is
     re-laid by recording it, not by the setting.

  Without recorded periods this is the twelve-month schedule from fiscal_year_start_month alone."""
  recorded = _recorded_fiscal_years(settings)
  found: dict[str, DeadlineFiscalYear] = {}

  def add(end: str, start: str) -> None:
    year = int(end[:4])
    if year in end_years and end[:7] not in found:
      found[end[:7]] = {"end_year": year, "end_month": int(end[5:7]), "start": start}

  if not recorded:
    end_month = _fiscal_year_end_month_for(settings) or 12
    for end_year in end_years:
      end = _month_end(end_year, end_month)
      add(end, _twelve_month_start(end))

  for fy in recorded:
    add(fy["end"], fy["start"])

  if recorded and recorded[0]["start"].endswith("-01") and not recorded[0].get("declared_first"):
    end = add_days_iso(recorded[0]["start"], -1)
    add(end, _twelve_month_start(end))

  horizon = f"{max(end_years)}-12-31"
  for index, fy in enumerate(recorded):
    next_recorded = recorded[index + 1]["start"] if index + 1 < len(recorded) else None
    year = next_fiscal_year_range(fy["end"])
    while year["end"] <= horizon and (next_recorded is None or year["end"] < next_recorded):
      add(year["end"], year["start"])
      year = next_fiscal_year_range(year["end"])

  return sorted(found.values(), key=lambda fy: (fy["end_year"], fy["end_month"]))


def fiscal_year_end_month_in(year: int, settings: Mapping[str, Any]) -> int:
  """fiscalYearEndMonthIn: month (1-12) the räkenskapsår named by `year` ends, `year` being the calendar year it ends in: the
  key of a helårsmoms period. The later one when an omläggning ends two in one calendar year; the settings month when no
  year ends in `year`; December when that is not configured either.

  Always December for a form bound to the calendar year, whatever a stored year says: the generator labels that form's
  helårsmoms by the calendar year (get_vat_deadline_for_period), so an enskild firma imported on broken years keeps one key
  for its filing and its deadline row."""
  if _bound_to_calendar_year(settings):
    return 12
  years = fiscal_years_ending_in([year], settings)
  return years[-1]["end_month"] if years else _fiscal_year_end_month_for(settings) or 12


def fiscal_year_end_key(end_year: int, end_month: int) -> str:
  """fiscalYearEndKey: the key a helårsmoms period is known by in eu_trade_fiscal_year_ends, the month it ends (YYYY-MM)."""
  return f"{end_year}-{end_month:02d}"


def _annual_vat_deadline(fiscal_year_end_month: int, fiscal_year_end_year: int, settings: Mapping[str, Any]) -> tuple[int, int, int]:
  """The (year, month, day) a helårsmoms declaration is due.

  Enskild firma (calendar year only, BFL 3 kap.): without EU trade the annual momsdeklaration follows the income tax return
  (12 May); with EU trade it is due 26 February (26 kap. 33-33a §§ SFL, Skatteverket's published helårsmoms schedule). Every
  juridisk person (AB, ideell förening) follows the räkenskapsår schedule below."""
  end_year, end_month = fiscal_year_end_year, fiscal_year_end_month
  if fiscal_year_locked_to_calendar(settings["entity_type"]):
    return (end_year + 1, 2, 26) if settings["vat_has_eu_trade"] else (end_year + 1, 5, 12)
  if settings["vat_has_eu_trade"]:
    # A 26 December due date lands on annandag jul; the banking-day adjustment moves it to Skatteverket's published 27th (or
    # later).
    return (end_year + (1 if end_month >= 11 else 0), (end_month + 1) % 12 + 1, 26)
  paper = settings.get("vat_filing_method") == "paper"
  if end_month <= 4:
    return (end_year, 11 if paper else 12, 12)
  if end_month <= 6:
    return (end_year, 12, 27) if paper else (end_year + 1, 1, 17)
  if end_month <= 8:
    return (end_year + 1, 3 if paper else 4, 12)
  return (end_year + 1, 7, 12) if paper else (end_year + 1, 8, 17)


def get_vat_deadline_for_period(period_type: str, year: int, period: int, settings: Mapping[str, Any]) -> DeadlineInstance | None:
  """getVatDeadlineForPeriod: the raw statutory VAT filing date for one reporting period (monthly, quarterly, yearly).
  Banking-day adjustment is deliberately left to callers, matching the other deadline configs whose generated instances are
  adjusted by the generator."""
  if period_type == "monthly":
    if not 1 <= period <= 12:
      return None
    over_40m = settings.get("vat_taxable_base_over_40m")
    carry, month_index = divmod(period - 1 + (1 if over_40m else 2), 12)
    day = 26 if over_40m else 17 if month_index in (0, 7) else 12
    return {
      "day": day,
      "month": month_index + 1,
      "year": year + carry,
      "period": f"{year}-{period:02d}",
      "period_label": f"{SWEDISH_MONTH_NAMES[period - 1]} {year}",
    }

  if period_type == "quarterly":
    if not 1 <= period <= 4:
      return None
    due_year, month, day = [(year, 5, 12), (year, 8, 17), (year, 11, 12), (year + 1, 2, 12)][period - 1]
    return {"day": day, "month": month, "year": due_year, "period": f"{year}-Q{period}", "period_label": f"Q{period} {year}"}

  entity_type = settings.get("entity_type")
  if period != 1 or not is_entity_type(entity_type):
    return None
  has_eu_trade = settings.get("vat_has_eu_trade")
  if not isinstance(has_eu_trade, bool):
    return None
  if not fiscal_year_locked_to_calendar(entity_type) and has_eu_trade is False and settings.get("vat_filing_method") not in ("electronic", "paper"):
    return None
  end_month = _fiscal_year_end_month_for(settings)
  if end_month is None:
    return None
  due_year, month, day = _annual_vat_deadline(end_month, year, settings)
  label = get_fiscal_year_label(end_month, year)
  return {"day": day, "month": month, "year": due_year, "period": label, "period_label": label}
