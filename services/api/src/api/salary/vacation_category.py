"""Vacation pools on a payslip line (port of src/lib/salary/vacation-category.ts, ported early by salary.api.01).
The day arithmetic runs on doubles through roundOre, as the TS did."""

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from api.money import round_ore_double, to_double
from api.salary.vacation_net_days import round_paid_days, stored_paid_days_per_day_off

VACATION_CATEGORIES = ("paid", "extra_paid", "saved", "unpaid", "advance")

VACATION_CATEGORY_VALIDATION_MESSAGE = "Semesterkategori kan bara anges på en semesterrad (item_type vacation)"
VACATION_SAVED_YEAR_VALIDATION_MESSAGE = "Sparår (vacation_saved_year) kan bara anges tillsammans med kategorin saved och måste vara ett fyrsiffrigt år"

_YEAR = re.compile(r"[0-9]{4}")


def validate_vacation_category_line(line: dict[str, Any]) -> str | None:
  category = line.get("vacation_category")
  saved_year = line.get("vacation_saved_year")
  if category is not None:
    if line.get("item_type") != "vacation":
      return VACATION_CATEGORY_VALIDATION_MESSAGE
    if category not in VACATION_CATEGORIES:
      return VACATION_CATEGORY_VALIDATION_MESSAGE
  if saved_year is not None:
    if category != "saved":
      return VACATION_SAVED_YEAR_VALIDATION_MESSAGE
    if not _YEAR.fullmatch(saved_year):
      return VACATION_SAVED_YEAR_VALIDATION_MESSAGE
  return None


def _num(value: Any) -> float:
  """`Number(x) || 0` for a day count (null, NaN and '' are 0)."""
  if value is None or isinstance(value, bool):
    return float(bool(value))
  try:
    f = to_double(value) if not isinstance(value, str) else float(value) if value.strip() else 0.0
  except (ValueError, TypeError):
    return 0.0
  return 0.0 if math.isnan(f) else f


def day_before(date_iso: str) -> str:
  """The day before an ISO date (the default vacation as-of date at cutover)."""
  return (date.fromisoformat(date_iso[:10]) - timedelta(days=1)).isoformat()


def effective_vacation_as_of_date(opening: dict[str, Any]) -> str:
  """The day an opening balance's pools are struck per: vacation_as_of_date, else the day before cutover_date."""
  as_of = opening.get("vacation_as_of_date")
  return _iso(as_of) if as_of is not None else day_before(_iso(opening["cutover_date"]))


def _iso(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


@dataclass
class VacationTakenSplit:
  paid: float = 0.0
  unpaid: float = 0.0
  advance: float = 0.0
  saved_by_year: dict[str, float] = field(default_factory=dict)


def split_vacation_taken(runs: list[dict[str, Any]], seed_saved: dict[str, Any], fallback_year: str) -> VacationTakenSplit:
  """The booked runs' vacation days (chronological) split by category, in paid days: a run's days off count at the
  factor it was calculated with (vacation_paid_days_per_day_off: 1.25 at four days a week; absent counts one for one,
  Semesterlagen 12 a §). paid is vacation_days_taken minus the categorized non-paid lines; unnamed saved lines take the
  oldest seeded year first. Sums keep four decimals (round_paid_days)."""
  split = VacationTakenSplit()
  seed_years = sorted(year for year in seed_saved if _num(seed_saved[year]) > 0)

  def consume_saved(year: str, days: float) -> None:
    split.saved_by_year[year] = round_paid_days(split.saved_by_year.get(year, 0.0) + days)

  def allocate_oldest_first(days: float) -> None:
    left = days
    for year in seed_years:
      if left <= 0:
        break
      available = round_paid_days(_num(seed_saved[year]) - split.saved_by_year.get(year, 0.0))
      if available <= 0:
        continue
      take = min(available, left)
      consume_saved(year, take)
      left = round_paid_days(left - take)
    if left > 0:
      consume_saved(seed_years[0] if seed_years else fallback_year, left)

  for run in runs:
    factor = stored_paid_days_per_day_off(run.get("vacation_paid_days_per_day_off"))
    non_paid = 0.0
    lines = [li for li in (run.get("line_items") or []) if li.get("item_type") == "vacation" and _num(li.get("quantity")) > 0]
    unnamed_saved = 0.0
    for li in lines:
      days = round_paid_days(_num(li.get("quantity")) * factor)
      category = li.get("vacation_category")
      if category == "saved":
        non_paid = round_paid_days(non_paid + days)
        if li.get("vacation_saved_year"):
          consume_saved(li["vacation_saved_year"], days)
        else:
          unnamed_saved = round_paid_days(unnamed_saved + days)
      elif category == "unpaid":
        non_paid = round_paid_days(non_paid + days)
        split.unpaid = round_paid_days(split.unpaid + days)
      elif category == "advance":
        non_paid = round_paid_days(non_paid + days)
        split.advance = round_paid_days(split.advance + days)
    if unnamed_saved > 0:
      allocate_oldest_first(unnamed_saved)
    split.paid = round_paid_days(split.paid + max(0.0, round_paid_days(round_paid_days(_num(run.get("vacation_days_taken")) * factor) - non_paid)))
  return split


def remaining_saved_days(seed: dict[str, Any] | None, taken: dict[str, Any] | None) -> dict[str, float]:
  """Sparade dagar left per origin year: seed minus consumption; consumption from an unseeded year is negative."""
  out: dict[str, float] = {}
  seed = seed or {}
  taken = taken or {}
  for year, days in seed.items():
    out[year] = round_ore_double(_num(days) - _num(taken.get(year)))
  for year, days in taken.items():
    if year in seed:
      continue
    consumed = _num(days)
    if consumed > 0:
      out[year] = round_ore_double(-consumed)
  return out


def sum_days(record: dict[str, Any] | None) -> float:
  total = 0.0
  for d in (record or {}).values():
    total += _num(d)
  return round_ore_double(total)
