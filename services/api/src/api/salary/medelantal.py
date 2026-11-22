"""Medelantal anställda: time-weighted FTE average across a fiscal period (port of src/lib/salary/medelantal.ts).

Per ÅRL 5:20 § the medelantal disclosure is the average number of full-time-equivalent employees over the
räkenskapsår, not a snapshot headcount. An employee hired on July 1 of a calendar-year FY counts as 0.5; an employee
on 50 % degree employed all year counts as 0.5; an employee hired Mar 1 at 80 % and terminated Aug 31 counts as
(184 days / 365 days) x 0.80, about 0.40.

Inputs come from public.employees: employment_start (DATE NOT NULL), employment_end (DATE, null while employed) and
employment_degree (0 < degree <= 100, default 100). The result is rounded to the nearest whole employee (JS
Math.round: a half rounds up), the Swedish ÅR disclosure convention.

Dates are ISO 'YYYY-MM-DD' strings and are compared as strings, as the TS did.
"""

import math
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict

from api.money import js_math_round


class EmployeePeriodInput(TypedDict):
  employment_start: str
  employment_end: str | None
  employment_degree: float | int | Decimal


def _inclusive_days(start_iso: str, end_iso: str) -> int:
  """Inclusive day count between two ISO dates. 2025-01-01..2025-12-31 = 365. An unparseable date counts 0."""
  try:
    start = date.fromisoformat(start_iso)
    end = date.fromisoformat(end_iso)
  except (TypeError, ValueError):
    return 0
  if end < start:
    return 0
  return (end - start).days + 1


def compute_medelantal_anstallda(employees: Iterable[Mapping[str, Any]], period_start_iso: str, period_end_iso: str) -> int:
  """The FTE-weighted medelantal anställda for a fiscal period (both bounds inclusive), rounded to a whole number;
  0 when nothing overlaps."""
  period_days = _inclusive_days(period_start_iso, period_end_iso)
  if period_days == 0:
    return 0

  total_fte_days = 0.0
  for e in employees:
    overlap_start = e["employment_start"] if e["employment_start"] > period_start_iso else period_start_iso
    employment_end = e.get("employment_end")
    if employment_end is None:
      employment_end = period_end_iso
    overlap_end = employment_end if employment_end < period_end_iso else period_end_iso
    if overlap_start > overlap_end:
      continue
    overlap_days = _inclusive_days(overlap_start, overlap_end)
    degree_factor = min(100.0, max(0.0, float(e["employment_degree"]))) / 100
    total_fte_days += overlap_days * degree_factor

  return int(js_math_round(total_fte_days / period_days))


def has_medelantal_override(override: Any) -> bool:
  """Whether a manual medelantal figure is set (0 included: "no employees" as a deliberate statement). The one
  predicate the resolver and the note builder share."""
  if isinstance(override, bool) or not isinstance(override, int | float | Decimal):
    return False
  value = float(override)
  return math.isfinite(value) and value >= 0


def resolve_medelantal_anstallda(override: Any, employees: Iterable[Mapping[str, Any]], period_start_iso: str, period_end_iso: str) -> int:
  """The figure the årsredovisning discloses: the manual override from arsredovisning_narratives when set, otherwise
  the FTE average. One resolver so the PDF note, the iXBRL fact and any other reader cannot disagree."""
  if has_medelantal_override(override):
    return int(js_math_round(float(override)))
  return compute_medelantal_anstallda(employees, period_start_iso, period_end_iso)
