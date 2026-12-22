"""The banking days a payment can execute on (port of src/lib/payments/bank-days.ts).

A bank executes a payment on a banking day, and Open Payments takes an execution date only when it is "a valid banking
day, not a weekend or holiday, between 1 day and 12 months from today" (its EXECUTION_DATE_INVALID). Same-day payments are
therefore never offered: the earliest date is the first banking day after today, and every date that leaves here is a
banking day on or after the one asked for. Dates are YYYY-MM-DD; today is the Stockholm date.
"""

from datetime import date, timedelta

from api.tax.swedish_holidays import get_next_banking_day, is_banking_day

_DAY = timedelta(days=1)


def next_bank_day_iso(iso: str) -> str:
  """The first banking day on or after the given date."""
  return get_next_banking_day(date.fromisoformat(iso)).isoformat()


def earliest_execution_date_iso(today: str) -> str:
  """The first banking day strictly after today: the earliest execution date the provider accepts."""
  return get_next_banking_day(date.fromisoformat(today) + _DAY).isoformat()


def execution_date_for(wanted: str, today: str) -> str:
  """The execution date for the day someone wanted: the first banking day on or after it, and never before the earliest
  the provider accepts."""
  return max(next_bank_day_iso(wanted), earliest_execution_date_iso(today))


def bank_day_on_or_before_iso(iso: str) -> str:
  """The last banking day on or before the given date: the day a payment due on a weekend or holiday leaves so it still
  lands by its due date instead of the next banking day after it."""
  return iso if is_banking_day(date.fromisoformat(iso)) else previous_bank_day_iso(iso)


def previous_bank_day_iso(iso: str) -> str:
  """The last banking day strictly before the given date. A salary file to Swedbank asks for this day before payday:
  Swedbank's requested execution date is its debit day, and a salary reaches the employee the banking day after it (MIG 2.0
  Appendix, Salary Payments)."""
  try:
    day = date.fromisoformat(iso) - _DAY
  except ValueError as e:
    raise ValueError(f"Ogiltigt datum: {iso}") from e
  while not is_banking_day(day):
    day -= _DAY
  return day.isoformat()
