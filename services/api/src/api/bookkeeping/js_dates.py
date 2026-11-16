"""Calendar arithmetic as JS Date did it for the date-only helpers the bookkeeping port carries (proleptic
Gregorian, any year; the civil-days algorithm). Used where the TS leaned on Date.UTC or new Date(y, m, 0) rolling a
month or day over."""


def days_from_civil(year: int, month: int, day: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date (any year, month 1-12)."""
  y = year - (1 if month <= 2 else 0)
  era = y // 400  # floor division: the algorithm's era for any sign
  yoe = y - era * 400
  doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468


def civil_from_days(days: int) -> tuple[int, int, int]:
  """The (year, month, day) of a day count since 1970-01-01."""
  z = days + 719468
  era = z // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  day = doy - (153 * mp + 2) // 5 + 1
  month = mp + (3 if mp < 10 else -9)
  return yoe + era * 400 + (1 if month <= 2 else 0), month, day


def last_day_of_month(year: int, month: int) -> int:
  """new Date(year, month, 0).getDate(): the last day of 1-based `month`, rolling an out-of-range month over to the
  neighbouring year; a year 0..99 is 19xx, as the Date constructor reads it."""
  if 0 <= year <= 99:
    year += 1900
  ym = year * 12 + month
  y, m = ym // 12, ym % 12 + 1
  return civil_from_days(days_from_civil(y, m, 1) - 1)[2]
