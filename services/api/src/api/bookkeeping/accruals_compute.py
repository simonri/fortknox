"""Pure date/amount math for periodisering (accrual schedules) (port of lib/bookkeeping/accruals/compute.ts, ported
early by bookkeeping.api.01).

All dates are ISO strings (YYYY-MM-DD) handled numerically, independent of server timezone. Amounts are Decimal;
öre math follows the TS (Math.round(total * 100), then whole öre per month).
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from api.money import Number, js_math_round, to_double


@dataclass(frozen=True, slots=True)
class InstallmentPlan:
  # First day of the calendar month, ISO date.
  period_month: str
  amount: Decimal


def _parse_iso(value: str) -> tuple[int, int]:
  try:
    year = int(value[0:4])
    month = int(value[5:7])
  except ValueError:
    raise ValueError(f"Invalid ISO date: {value}") from None
  if month < 1 or month > 12:
    raise ValueError(f"Invalid ISO date: {value}")
  return year, month


def _to_month_iso(year: int, month: int) -> str:
  return f"{year}-{month:02d}-01"


def first_of_month(value: str) -> str:
  """'2026-01-15' → '2026-01-01'."""
  year, month = _parse_iso(value)
  return _to_month_iso(year, month)


def count_calendar_months(period_start: str, period_end: str) -> int:
  """Number of calendar months touched by [period_start, period_end], inclusive."""
  sy, sm = _parse_iso(period_start)
  ey, em = _parse_iso(period_end)
  months = (ey - sy) * 12 + (em - sm) + 1
  if months < 1:
    raise ValueError(f"Period end {period_end} precedes period start {period_start}")
  return months


def list_calendar_months(period_start: str, period_end: str) -> list[str]:
  """First-of-month ISO dates for every calendar month in the period."""
  months = count_calendar_months(period_start, period_end)
  sy, sm = _parse_iso(period_start)
  result: list[str] = []
  for i in range(months):
    total = sy * 12 + (sm - 1) + i
    result.append(_to_month_iso(total // 12, (total % 12) + 1))
  return result


def compute_installment_amounts(total_amount: Number, months: int) -> list[Decimal]:
  """Split a total over N months so the installments sum to the total EXACTLY: an even split in öre, the remainder
  öre one per month from the first month. Raises when the total cannot give every month at least 1 öre (the DB CHECK
  requires every installment amount > 0)."""
  if not isinstance(months, int) or months < 1:
    raise ValueError(f"Invalid month count: {months}")
  total_ore = int(js_math_round(to_double(total_amount) * 100))
  if total_ore < months:
    raise ValueError(f"Amount {total_amount} is too small to spread over {months} months")
  base_ore = total_ore // months
  remainder = total_ore - base_ore * months
  return [Decimal(base_ore + (1 if i < remainder else 0)) / 100 for i in range(months)]


def compute_installments(total_amount: Number, period_start: str, period_end: str) -> list[InstallmentPlan]:
  """Full plan: one installment per calendar month in the period."""
  month_list = list_calendar_months(period_start, period_end)
  amounts = compute_installment_amounts(total_amount, len(month_list))
  return [InstallmentPlan(period_month=m, amount=amounts[i]) for i, m in enumerate(month_list)]


def max_iso_date(*dates: str | None) -> str:
  """Latest of any number of ISO dates (lexicographic compare is safe)."""
  present = [d for d in dates if d]
  if not present:
    raise ValueError("maxIsoDate requires at least one date")
  return max(present)


def day_after(value: str) -> str:
  """'2026-03-31' → '2026-04-01' (day after, calendar-correct)."""
  return (date(int(value[0:4]), int(value[5:7]), int(value[8:10])) + timedelta(days=1)).isoformat()
