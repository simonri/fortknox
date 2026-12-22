"""Swedish holidays including Easter (port of src/lib/tax/swedish-holidays.ts), implemented ahead of tax.api.03 because the
supplier payment batch pays a weekend or holiday due date on the banking day before it (docs/port/DECISIONS.md,
banking.delta.09). Pinned to the TS by the salary/is_swedish_holiday_iso parity fixture.

The TS worked on local-time Dates that only ever move whole days: calendar dates here."""

from datetime import date, timedelta
from functools import cache


def calculate_easter_sunday(year: int) -> date:
  """Easter Sunday by the anonymous Gregorian (Meeus/Jones/Butcher) algorithm."""
  a = year % 19
  b = year // 100
  c = year % 100
  d = b // 4
  e = b % 4
  f = (b + 8) // 25
  g = (b - f + 1) // 3
  h = (19 * a + b - d - g + 15) % 30
  i = c // 4
  k = c % 4
  ll = (32 + 2 * e + 2 * i - h - k) % 7
  m = (a + 11 * h + 22 * ll) // 451
  month, day = divmod(h + ll - 7 * m + 114, 31)
  return date(year, month, day + 1)


@cache
def get_swedish_holidays(year: int) -> tuple[str, ...]:
  """All Swedish public holidays of a year, YYYY-MM-DD."""
  easter = calculate_easter_sunday(year)
  # Friday between June 19-25.
  midsommarafton = next(d for d in (date(year, 6, 19) + timedelta(days=n) for n in range(7)) if d.isoweekday() == 5)
  # Saturday between Oct 31 - Nov 6.
  alla_helgons_dag = next(d for d in (date(year, 10, 31) + timedelta(days=n) for n in range(7)) if d.isoweekday() == 6)
  return tuple(
    d.isoformat()
    for d in (
      date(year, 1, 1),  # Nyårsdagen
      date(year, 1, 6),  # Trettondedag jul
      date(year, 5, 1),  # Första maj
      date(year, 6, 6),  # Sveriges nationaldag
      date(year, 12, 24),  # Julafton
      date(year, 12, 25),  # Juldagen
      date(year, 12, 26),  # Annandag jul
      date(year, 12, 31),  # Nyårsafton
      easter - timedelta(days=2),  # Långfredagen
      easter - timedelta(days=1),  # Påskafton
      easter,  # Påskdagen
      easter + timedelta(days=1),  # Annandag påsk
      easter + timedelta(days=39),  # Kristi himmelsfärdsdag
      easter + timedelta(days=49),  # Pingstdagen
      midsommarafton,
      midsommarafton + timedelta(days=1),  # Midsommardagen
      alla_helgons_dag,
    )
  )


def is_banking_day(day: date) -> bool:
  """Not a weekend, not a holiday."""
  return day.isoweekday() < 6 and day.isoformat() not in get_swedish_holidays(day.year)


def get_next_banking_day(day: date) -> date:
  """The date itself when it is a banking day, else the next one that is."""
  while not is_banking_day(day):
    day += timedelta(days=1)
  return day
