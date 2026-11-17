"""Proposing a new fiscal period (räkenskapsår) for the "Skapa räkenskapsår" dialog (port of
lib/bookkeeping/suggest-fiscal-period.ts).

All date math is UTC, as the TS's setUTCMonth/setUTCDate on `T00:00:00Z` dates: a month step keeps the day of month
and lets it overflow into the next month (2024-02-29 + 12 months is 2025-03-01), then day 0 is the last day of the
month before. The periods are mappings with `period_start` / `period_end` (and `id` for resolve_current_period_id).
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.bookkeeping.js_dates import civil_from_days, days_from_civil
from api.common.dates import add_days_iso


class SuggestedPeriod(TypedDict):
  name: str
  period_start: str
  period_end: str


def fiscal_year_name(start: str, end: str) -> str:
  """`Räkenskapsår 2025`, or `Räkenskapsår 2024/2025` when the year straddles two calendar years."""
  start_year = start[:4]
  end_year = end[:4]
  return f"Räkenskapsår {start_year}" if start_year == end_year else f"Räkenskapsår {start_year}/{end_year}"


_period_name = fiscal_year_name

# /^Räkenskapsår \d{4}(\/\d{4})?$/ as JS matches it: ASCII digits, no trailing newline.
_DERIVED_NAME = re.compile(r"Räkenskapsår [0-9]{4}(/[0-9]{4})?")
# String.prototype.trim's whitespace: WhiteSpace plus LineTerminator.
_JS_WHITESPACE = "\t\n\v\f\r                  　﻿"
_ISO_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


def is_derived_fiscal_year_name(name: str) -> bool:
  """True when `name` has the shape fiscal_year_name produces, whatever the years say."""
  return _DERIVED_NAME.fullmatch(name.strip(_JS_WHITESPACE)) is not None


type _Ymd = tuple[int, int, int]


def _parse(iso: str) -> _Ymd:
  """`new Date(iso + 'T00:00:00Z')` as a UTC (year, month, day), a day past the month's end rolling over; the TS's
  later toISOString throws on an Invalid Date, ValueError here."""
  match = _ISO_DATE.fullmatch(iso)
  if not match:
    raise ValueError("Invalid time value")
  year, month, day = (int(g) for g in match.groups())
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    raise ValueError("Invalid time value")
  return civil_from_days(days_from_civil(year, month, day))


def _set_utc_month(ymd: _Ymd, month_index: int) -> _Ymd:
  """`d.setUTCMonth(monthIndex)` (0-based, may be out of range): the day of month is kept and overflows."""
  year, _, day = ymd
  total = year * 12 + month_index
  y, m = total // 12, total % 12 + 1
  return civil_from_days(days_from_civil(y, m, 1) + day - 1)


def _set_utc_date(ymd: _Ymd, day: int) -> _Ymd:
  """`d.setUTCDate(day)`: day 0 is the last day of the previous month."""
  year, month, _ = ymd
  return civil_from_days(days_from_civil(year, month, 1) + day - 1)


def _iso(ymd: _Ymd) -> str:
  """`toISOString().split('T')[0]`."""
  year, month, day = ymd
  year_text = f"{year:04d}" if 0 <= year <= 9999 else f"{'-' if year < 0 else '+'}{abs(year):06d}"
  return f"{year_text}-{month:02d}-{day:02d}"


def _twelve_months_on_end(start_str: str) -> str:
  """12 months after start, last day of the prior month."""
  end = _parse(start_str)
  end = _set_utc_month(end, end[1] - 1 + 12)
  return _iso(_set_utc_date(end, 0))


def compute_suggested_period(entry_date: str, periods: Sequence[Mapping[str, Any]]) -> SuggestedPeriod:
  """Suggest a fiscal period for the create dialog from the date being booked and the company's periods:
  - no periods: the calendar year around the entry date;
  - entry date before the earliest period: a year ending the day before it (backfill);
  - entry date in an interior gap: a year from the day after the left neighbour, capped before the right neighbour;
  - otherwise: the next year chaining forward off the latest period.
  """
  if len(periods) == 0:
    year = entry_date.split("-")[0]
    return {"name": f"Räkenskapsår {year}", "period_start": f"{year}-01-01", "period_end": f"{year}-12-31"}

  # A stable sort on period_start (localeCompare on ASCII dates orders as plain comparison).
  ordered = sorted(periods, key=lambda p: p["period_start"])
  earliest = ordered[0]
  latest = ordered[-1]

  if entry_date < earliest["period_start"]:
    # Backward: end = day before earliest start, start = 11 months back, 1st of month.
    end_str = add_days_iso(earliest["period_start"], -1)
    start = _parse(end_str)
    start = _set_utc_month(start, start[1] - 1 - 11)
    start_str = _iso(_set_utc_date(start, 1))
    return {"name": _period_name(start_str, end_str), "period_start": start_str, "period_end": end_str}

  # Interior gap: between the earliest and latest period but inside none of them.
  containing = next((p for p in ordered if p["period_start"] <= entry_date <= p["period_end"]), None)
  if containing is None and entry_date <= latest["period_end"]:
    left = next(p for p in reversed(ordered) if p["period_end"] < entry_date)
    right = next(p for p in ordered if p["period_start"] > entry_date)

    start_str = add_days_iso(left["period_end"], 1)
    end_str = _twelve_months_on_end(start_str)
    # Cap at the day before the right neighbour starts so we never overlap it.
    gap_end = add_days_iso(right["period_start"], -1)
    if gap_end < end_str:
      end_str = gap_end
    return {"name": _period_name(start_str, end_str), "period_start": start_str, "period_end": end_str}

  # Forward: start = day after latest end, end = 12 months later (last day of month).
  start_str = add_days_iso(latest["period_end"], 1)
  end_str = _twelve_months_on_end(start_str)
  return {"name": _period_name(start_str, end_str), "period_start": start_str, "period_end": end_str}


def suggest_seed_date(periods: Sequence[Mapping[str, Any]], today: str) -> str:
  """Seed date for the settings dialog: the start of the earliest gap between consecutive periods, else the day after
  the latest period ends, else today."""
  if len(periods) == 0:
    return today
  ordered = sorted(periods, key=lambda p: p["period_start"])
  for i in range(len(ordered) - 1):
    gap_start = add_days_iso(ordered[i]["period_end"], 1)
    if gap_start < ordered[i + 1]["period_start"]:
      return gap_start
  return add_days_iso(ordered[-1]["period_end"], 1)


def resolve_current_period_id(periods: Sequence[Mapping[str, Any]], today: str) -> str | None:
  """The räkenskapsår a period-scoped view defaults to: the one containing today, else the most recent one already
  started, else the earliest, else None (no periods: the caller shows all years)."""
  if len(periods) == 0:
    return None
  containing = next((p for p in periods if p["period_start"] <= today <= p["period_end"]), None)
  if containing is not None:
    return containing["id"]
  # Python's sort stays stable under reverse=True, as the TS's comparator sort keeps equal starts in order.
  started = sorted((p for p in periods if p["period_start"] <= today), key=lambda p: p["period_start"], reverse=True)
  if started:
    return started[0]["id"]
  return sorted(periods, key=lambda p: p["period_start"])[0]["id"]
