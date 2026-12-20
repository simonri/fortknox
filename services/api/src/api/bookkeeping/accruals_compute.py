"""Pure date/amount math for periodisering (accrual schedules) (port of lib/bookkeeping/accruals/compute.ts, ported
early by bookkeeping.api.01).

All dates are ISO strings (YYYY-MM-DD) handled numerically, independent of server timezone. Amounts are Decimal;
öre math follows the TS (Math.round(total * 100), then whole öre per month).
"""

import calendar
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.bookkeeping.js_dates import civil_from_days, days_from_civil
from api.common.js_json import js_to_number
from api.money import Number, from_double, js_math_round, to_double


@dataclass(frozen=True, slots=True)
class InstallmentPlan:
  # First day of the calendar month, ISO date.
  period_month: str
  amount: Decimal


def _js_int(value: float) -> int | None:
  """The value when Number.isInteger holds for it, else None."""
  if math.isfinite(value) and value == math.floor(value):
    return int(value)
  return None


def _parse_iso(value: str) -> tuple[int, int]:
  # Number(slice), as the TS: ' 1' and '1.' parse, '0_1' does not.
  year = _js_int(js_to_number(value[0:4]))
  month = _js_int(js_to_number(value[5:7]))
  if year is None or month is None or month < 1 or month > 12:
    raise ValueError(f"Invalid ISO date: {value}")
  return year, month


def _to_month_iso(year: int, month: int) -> str:
  return f"{year}-{month:02d}-01"


def _to_iso_slice(year: int, month: int, day: int) -> str:
  """toISOString().slice(0, 10): an expanded (±YYYYYY) year cuts the day off, as it did in the TS."""
  year_text = f"{year:04d}" if 0 <= year <= 9999 else f"{'+' if year > 0 else '-'}{abs(year):06d}"
  return f"{year_text}-{month:02d}-{day:02d}"[:10]


def first_of_month(value: str) -> str:
  """'2026-01-15' → '2026-01-01'."""
  year, month = _parse_iso(value)
  return _to_month_iso(year, month)


def last_of_month(value: str) -> str:
  """'2026-09-01' → '2026-09-30', '2028-02-10' → '2028-02-29' (Date.UTC(year, month, 0): a year 0..99 is 19xx)."""
  year, month = _parse_iso(value)
  if 0 <= year <= 99:
    year += 1900
  return _to_iso_slice(year, month, calendar.monthrange(year, month)[1])


def count_calendar_months(period_start: str, period_end: str) -> int:
  """Number of calendar months touched by [period_start, period_end], inclusive."""
  sy, sm = _parse_iso(period_start)
  ey, em = _parse_iso(period_end)
  months = (ey - sy) * 12 + (em - sm) + 1
  if months < 1:
    raise ValueError(f"Period end {period_end} precedes period start {period_start}")
  return months


def accrual_covers_only_invoice_month(invoice_date: str, period_start: str, period_end: str) -> bool:
  """The whole period lies in the invoice's own month."""
  invoice_month = invoice_date[0:7]
  return period_start[0:7] == invoice_month and period_end[0:7] == invoice_month


def invoice_month_only_accrual_rows(invoice_date: str, items: Sequence[Any]) -> list[int]:
  """Indexes of the rows whose periodisering period lies wholly in the invoice month; rows without both dates carry
  no periodisering and are skipped."""
  rows: list[int] = []
  for index, item in enumerate(items):
    start = getattr(item, "accrual_period_start", None)
    end = getattr(item, "accrual_period_end", None)
    if start and end and accrual_covers_only_invoice_month(invoice_date, start, end):
      rows.append(index)
  return rows


def list_calendar_months(period_start: str, period_end: str) -> list[str]:
  """First-of-month ISO dates for every calendar month in the period."""
  months = count_calendar_months(period_start, period_end)
  sy, sm = _parse_iso(period_start)
  result: list[str] = []
  for i in range(months):
    total = sy * 12 + (sm - 1) + i
    # Math.floor(total / 12) and JS's truncating %, which differ from // and % only for a negative year.
    result.append(_to_month_iso(math.floor(total / 12), int(math.fmod(total, 12)) + 1))
  return result


def compute_installment_amounts(total_amount: Number, months: int) -> list[Decimal]:
  """Split a total over N months so the installments sum to the total EXACTLY: an even split in öre, the remainder
  öre one per month from the first month. Raises when the total cannot give every month at least 1 öre (the DB CHECK
  requires every installment amount > 0)."""
  if not isinstance(months, int) or months < 1:
    raise ValueError(f"Invalid month count: {months}")
  # The TS's doubles throughout: exact for any real amount, and past 2^53 öre the same rounding Node does.
  total_ore = js_math_round(to_double(total_amount) * 100)
  if not total_ore >= months:
    raise ValueError(f"Amount {total_amount} is too small to spread over {months} months")
  base_ore = math.floor(total_ore / months)
  remainder = total_ore - base_ore * months
  return [from_double((base_ore + (1 if i < remainder else 0)) / 100) for i in range(months)]


def accrued_cost_release_dates(period_start: str, period_end: str) -> list[str]:
  """The dates an upplupen kostnad (29xx) books on: the last day of every calendar month in the period, the day the
  cost belongs to."""
  return [last_of_month(month) for month in list_calendar_months(period_start, period_end)]


def compute_installments(total_amount: Number, period_start: str, period_end: str) -> list[InstallmentPlan]:
  """Full plan: one installment per calendar month in the period."""
  month_list = list_calendar_months(period_start, period_end)
  amounts = compute_installment_amounts(total_amount, len(month_list))
  return [InstallmentPlan(period_month=m, amount=amounts[i]) for i, m in enumerate(month_list)]


def replan_pending_installments(*, total_amount: Number, period_start: str, period_end: str, posted: Sequence[Mapping[str, Any]]) -> list[InstallmentPlan]:
  """The pending months of a schedule re-planned over [period_start, period_end]: every calendar month in the period
  without a posted installment (`posted` rows carry period_month and amount), with what remains (total minus posted)
  split as compute_installment_amounts splits a new schedule. Posted months stay as they are, so the posted and the
  new months cover the period exactly once. Raises when a posted month lies after the new period, when no month is
  left to plan, or when the remainder is too small to spread."""
  months = list_calendar_months(period_start, period_end)
  posted_months = list(dict.fromkeys(p["period_month"] for p in posted))
  for month in posted_months:
    if month > months[-1]:
      raise ValueError(f"Posted month {month} lies after the new period end {period_end}")
  open_months = [month for month in months if month not in posted_months]
  if not open_months:
    raise ValueError("No month is left to plan")
  posted_ore = sum(js_math_round(to_double(p["amount"]) * 100) for p in posted)
  remaining = from_double((js_math_round(to_double(total_amount) * 100) - posted_ore) / 100)
  amounts = compute_installment_amounts(remaining, len(open_months))
  return [InstallmentPlan(period_month=m, amount=amounts[i]) for i, m in enumerate(open_months)]


def max_iso_date(*dates: str | None) -> str:
  """Latest of any number of ISO dates (lexicographic compare is safe)."""
  present = [d for d in dates if d]
  if not present:
    raise ValueError("maxIsoDate requires at least one date")
  return max(present)


# ±8.64e15 ms, the Date range; toISOString beyond it throws.
_MAX_DAYS = 100_000_000


def day_after(value: str) -> str:
  """'2026-03-31' → '2026-04-01' (day after, calendar-correct). new Date(Date.UTC(y, m - 1, d + 1)).toISOString():
  an out-of-range day or month rolls over, a two-digit year is 19xx, and a non-number is toISOString's RangeError."""
  parts = [js_to_number(value[0:4]), js_to_number(value[5:7]), js_to_number(value[8:10])]
  if not all(math.isfinite(p) for p in parts):
    raise ValueError("Invalid time value")
  # MakeDay: ToIntegerOrInfinity on each part; Date.UTC maps a year 0..99 to 1900..1999.
  year, month, day = (math.trunc(p) for p in parts)
  if 0 <= year <= 99:
    year += 1900
  ym = year * 12 + (month - 1)
  days = days_from_civil(math.floor(ym / 12), ym - math.floor(ym / 12) * 12 + 1, 1) + day
  if abs(days) > _MAX_DAYS:
    raise ValueError("Invalid time value")
  return _to_iso_slice(*civil_from_days(days))


def deferral_release_date(period_month: str, release_day: int | None) -> str:
  """The day a deferral's month is released: the month's first day without a release day, else that day clamped to
  the month's last ('2026-02-01', 31 → '2026-02-28')."""
  if release_day is None:
    return first_of_month(period_month)
  if isinstance(release_day, bool) or not isinstance(release_day, int) or release_day < 1 or release_day > 31:
    raise ValueError(f"Invalid release day: {release_day}")
  last = last_of_month(period_month)
  return f"{last[:8]}{min(release_day, int(last[8:10])):02d}"
