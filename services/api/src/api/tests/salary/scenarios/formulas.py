"""Expected-side arithmetic for the payroll scenario catalogue (port of Accounted's
src/lib/salary/__tests__/scenarios/formulas.ts).

Every function restates one cited formula in a few lines of local arithmetic. Nothing imports the salary engine: an
expected figure computed by the helper under test would only prove the helper agrees with itself. Two shared inputs are
allowed because they are data and the money primitive, not engine logic: roundOre (round_ore_double: the figures are
the TS's doubles, as the engine's are) and Skatteverket's published 2026 monthly tax tables (SKV 434, bundled in
api.salary.tax_tables_fallback).

Rounding convention, stated once: a per-unit rate (dagslön, timlön, a kalenderdagslön, a semestertillägg per day) is
rounded to öre before it is multiplied, as a payslip prints an à-pris; a total is rounded to öre; skatteavdrag is in
whole kronor (SFF 22 kap. 1 §). Where an agreement prescribes none of this the scenario says so.
"""

import math
from datetime import date, timedelta
from typing import Literal

from api.money import js_math_round, round_ore_double
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES_2026


class Y2026:
  """2026 statutory figures, each from the swedish-payroll skill (catalogue.SRC)."""

  # social-charges.md:5-16
  avgifter_standard = 0.3142
  # social-charges.md:23 (ålderspensionsavgift only)
  avgifter_reduced = 0.1021
  # social-charges.md:25
  avgifter_youth = 0.2081
  youth_cap = 25000
  # social-charges.md:45
  prisbasbelopp = 59200
  # sick-pay.md:12-15
  sjuklon_rate = 0.8
  karens_factor = 0.2
  # sick-pay.md:19
  max_karens_per_12_months = 10
  # vacation-pay.md:11, Semesterlagen 16 b §
  procentregeln = 0.12
  # Semesterlagen 16 a § andra stycket
  sammalone_tillagg = 0.0043
  # benefits.md:52
  kostforman_lunch = 124


# The engine's documented day divisor (api.salary.work_schedule.LEGACY_DAILY_DIVISOR).
DAY_DIVISOR = 21


# Calendar


def weekday(day: str) -> int:
  """ISO weekday, 1 = Monday ... 7 = Sunday."""
  return date.fromisoformat(day).isoweekday()


def add_days(day: str, n: int) -> str:
  return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def dates_between(first: str, last: str) -> list[str]:
  """Every date from `first` to `last`, both included."""
  return [add_days(first, n) for n in range((date.fromisoformat(last) - date.fromisoformat(first)).days + 1)]


def weekdays_between(first: str, last: str) -> list[str]:
  """Monday to Friday dates in [first, last]. Public holidays are not excluded (the documented convention)."""
  return [d for d in dates_between(first, last) if weekday(d) <= 5]


def calendar_days(first: str, last: str) -> int:
  return len(dates_between(first, last))


# Pay rates


def dagslon(monthly: float, divisor: float = DAY_DIVISOR) -> float:
  """Dagslön: månadslön / 21, rounded to öre."""
  return round_ore_double(monthly / divisor)


def kalenderdagslon(monthly: float) -> float:
  """Kalenderdagslön: månadslön × 12 / 365, rounded to öre."""
  return round_ore_double((monthly * 12) / 365)


def timlon_annual(monthly: float, hours_per_week: float) -> float:
  """Timlön from a monthly salary: månadslön × 12 / (52 × veckoarbetstid), rounded to öre."""
  return round_ore_double((monthly * 12) / (52 * hours_per_week))


def karensavdrag_monthly(monthly: float) -> float:
  """Karensavdrag: 20 % of an average week's sjuklön, the week's sjuklön being 80 % of månadslön × 12 / 52."""
  return round_ore_double(Y2026.karens_factor * Y2026.sjuklon_rate * ((monthly * 12) / 52))


def karensavdrag_hourly(hourly: float, hours_per_week: float) -> float:
  """Karensavdrag for hourly pay: 20 % of 80 % of timlön × weekly hours."""
  return round_ore_double(Y2026.karens_factor * Y2026.sjuklon_rate * hourly * hours_per_week)


# Avgifter

type AvgiftTier = Literal["standard", "reduced", "exempt", "youth"]


def avgift_tier_2026(birth_year: int, payment_date: str) -> AvgiftTier:
  """The 2026 tier from the birth year alone (social-charges.md:20-25): born 1937 or earlier exempt, born 1938-1958
  reduced, born 2003-2007 youth from a payment in April 2026, else standard."""
  if birth_year <= 1937:
    return "exempt"
  if birth_year <= 1958:
    return "reduced"
  if 2003 <= birth_year <= 2007 and int(payment_date[5:7]) >= 4:
    return "youth"
  return "standard"


def avgift_rate(tier: AvgiftTier) -> float:
  match tier:
    case "exempt":
      return 0
    case "reduced":
      return Y2026.avgifter_reduced
    case "youth":
      return Y2026.avgifter_youth
    case _:
      return Y2026.avgifter_standard


def avgifter(basis: float, tier: AvgiftTier) -> float:
  """Avgifter on a month's underlag; the youth rate applies up to the cap, the standard rate above."""
  if tier == "youth" and basis > Y2026.youth_cap:
    below = round_ore_double(Y2026.youth_cap * Y2026.avgifter_youth)
    return round_ore_double(below + round_ore_double((basis - Y2026.youth_cap) * Y2026.avgifter_standard))
  return round_ore_double(basis * avgift_rate(tier))


# Tax


def table_tax(table: int, column: int, income: float) -> float:
  """Skatteavdrag from Skatteverket's 2026 monthly table: the row whose income bracket holds the income in whole
  kronor, the employee's column. Above 80 000 kr the row is a percentage of the whole income, öre dropped."""
  rows = FALLBACK_TAX_TABLES_2026.get(table)
  if not rows:
    raise ValueError(f"no 2026 tax table {table}")
  kronor = js_math_round(income)
  if kronor <= 0:
    return 0
  for row in rows:
    if kronor < row[0] or (row[1] != 0 and kronor > row[1]):
      continue
    value = row[column + 1]
    return math.floor((kronor * value) / 100) if row[8] == 1 else value
  raise ValueError(f"no bracket for {kronor} in table {table}")


def one_off_tax(amount: float, percent: float, rounding: Literal["truncate", "nearest"] = "truncate") -> float:
  """Engångsskatt: the one-off amount × the verified percentage, öre dropped (or to the nearest krona)."""
  exact = (js_math_round(amount * 100) * js_math_round(percent * 100)) / 1_000_000
  return js_math_round(exact) if rounding == "nearest" else math.trunc(exact)


# Premium windows (agreement scenarios)


def minutes(hhmm: str) -> int:
  """Minutes since midnight for 'HH:MM'."""
  h, m = hhmm.split(":")
  return int(h) * 60 + int(m)


def overlap_hours(shift_start: str, shift_end: str, win_start: str, win_end: str) -> float:
  """Hours of a shift [start, end) that fall inside a window [win_start, win_end) on the same calendar date (24:00 is
  written '24:00'). A shift that ends at or before it starts runs past midnight; only the part on its own date is
  counted here, the caller passes the next date for the rest."""
  start = minutes(shift_start)
  end = 24 * 60 if minutes(shift_end) <= start else minutes(shift_end)
  return max(0, min(end, minutes(win_end)) - max(start, minutes(win_start))) / 60


def ceil_half_hours(hours: float) -> float:
  """Round worked time up to whole half hours ("varje påbörjad halvtimme betalas som full halvtimme")."""
  return math.ceil(hours * 2 - 1e-9) / 2
