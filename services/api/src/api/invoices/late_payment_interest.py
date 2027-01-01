"""src/lib/invoices/late-payment-interest.ts (invoicing.api.07, at head by invoicing.delta.09): statutory late-payment
interest (dröjsmålsränta) per Räntelagen (1975:635).

3 §: on a claim with a due date fixed in advance, interest runs from the due date. 6 §: the yearly rate is "den vid varje
tid gällande referensräntan enligt 9 §" plus eight percentage points, so a delay that spans 1 January or 1 July is charged
at each half-year's own rate, not frozen at the due date's. Per half-year segment of the delay:

  interest = amount × (referensränta + 0.08) × days in segment / 365

summed over the segments and rounded to öre once (round_ore). The days are those after the due date up to and including
the as-of date; 365 days, not 360, as Swedish practice and Kronofogden do.

A company's own rate (`company_settings.reminder_interest_rate_override`) is applied flat for the whole delay, as typed.
Towards a consumer it is held at the referensränta plus 20 points (konsumentkreditlagen (2026:1011) 4 kap. 4 §, before it
19 a § of the 2010 act), a ceiling that follows the referensränta, so a capped delay is split per half-year too.

The math runs in the doubles the TS used; rates come back as the Decimal of that double.
"""

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from api.common.pdf.number_text import js_date_parse_ms
from api.money import Number, from_double, js_math_round, round_ore, to_double

REFERENSRANTA_HISTORY: tuple[tuple[str, float], ...] = (
  ("2022-01-01", 0.0),
  ("2022-07-01", 0.005),
  ("2023-01-01", 0.025),
  ("2023-07-01", 0.035),
  ("2024-01-01", 0.04),
  ("2024-07-01", 0.04),
  ("2025-01-01", 0.03),
  ("2025-07-01", 0.02),
  ("2026-01-01", 0.02),
  ("2026-07-01", 0.02),
  ("2027-01-01", 0.02),
)
"""Riksbankens referensränta (Räntelagen 9 §), each rate effective from its date until the next entry, ascending. Set twice
a year, on the last weekday before 1 January and 1 July; add the new row when Riksbanken publishes it. A date past the last
row keeps its rate. Source, read 2027-01-01: https://www.riksbank.se/sv/statistik/rantor-och-valutakurser/referensranta/"""

LATE_PAYMENT_PREMIUM = 0.08
"""8 procentenheter, Räntelagen 6 §."""

CONSUMER_RATE_CEILING_PREMIUM = 0.2
"""20 procentenheter, konsumentkreditlagen 4 kap. 4 §."""


def _referensranta_at(day: str) -> float:
  for start, rate in reversed(REFERENSRANTA_HISTORY):
    if day >= start:
      return rate
  return REFERENSRANTA_HISTORY[0][1]


def _consumer_rate_ceiling_at(day: str) -> float:
  # Rates have at most four decimals; adding two of them must not leave a 0.22000000000000003.
  return js_math_round((_referensranta_at(day) + CONSUMER_RATE_CEILING_PREMIUM) * 10_000) / 10_000


def get_consumer_rate_ceiling_at(day: str) -> Decimal:
  """The highest yearly rate a consumer can be charged on `day`."""
  return from_double(_consumer_rate_ceiling_at(day))


def get_referensranta_at(day: str) -> Decimal:
  """The referensränta in effect on `day` (YYYY-MM-DD) as a fraction; the first entry before the table starts."""
  return from_double(_referensranta_at(day))


def has_referensranta_for(day: str) -> bool:
  """Whether the table holds the row of the calendar half-year `day` falls in (Räntelagen 9 §: fixed per kalenderhalvår)."""
  half_year_start = f"{day[:4]}-{'01' if day[5:7] < '07' else '07'}-01"
  return any(start == half_year_start for start, _ in REFERENSRANTA_HISTORY)


def _annual_rate(day: str, override_rate: Number | None, consumer: bool) -> float:
  if override_rate is None:
    return _referensranta_at(day) + LATE_PAYMENT_PREMIUM
  override = to_double(override_rate)
  return min(override, _consumer_rate_ceiling_at(day)) if consumer else override


def get_annual_interest_rate(day: str, override_rate: Number | None = None, consumer: bool = False) -> Decimal:
  """The yearly rate in effect on `day`: the override when set (0 included), held at that day's ceiling for a consumer,
  else referensränta + 8 percentage points."""
  return from_double(_annual_rate(day, override_rate, consumer))


@dataclass(frozen=True, slots=True)
class LatePaymentInterestPeriod:
  """One segment of the delay at one rate, `from_date` and `to_date` inclusive (YYYY-MM-DD)."""

  from_date: str
  to_date: str
  days: int
  rate: Decimal


@dataclass(frozen=True, slots=True)
class LatePaymentInterestResult:
  rate: Decimal
  """Yearly rate on the last interest day (a fraction, 0.115 = 11.5%), for display."""
  amount: Decimal
  """Interest in the invoice's currency, rounded to öre."""
  from_date: str
  """The due date the interest counts from."""
  days: int
  """Days late, 0 when not late."""
  periods: list[LatePaymentInterestPeriod] = field(default_factory=list)
  """One entry per referensränta half-year the delay spans; [] when not late."""


def _days_between(from_day: str, to_day: str) -> int:
  """Whole days from `from_day` to `to_day` at UTC midnight; 0 when `to_day` is not after `from_day` or either is
  unreadable."""
  from_ms = js_date_parse_ms(f"{from_day}T00:00:00Z")
  to_ms = js_date_parse_ms(f"{to_day}T00:00:00Z")
  if from_ms is None or to_ms is None:
    return 0
  diff = math.floor((to_ms - from_ms) / 86_400_000)
  return diff if diff > 0 else 0


def _add_days(day: str, n: int) -> str:
  ms = js_date_parse_ms(f"{day}T00:00:00Z")
  if ms is None:
    raise ValueError("Invalid time value")
  return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms, days=n)).date().isoformat()


def _split_into_rate_periods(first_day: str, last_day: str, override_rate: Number | None, consumer: bool) -> list[LatePaymentInterestPeriod]:
  """The interest days first_day..last_day split at every referensränta change. An override never changes, so the delay is
  one period, unless a consumer's ceiling, which moves with the referensränta, can meet it."""
  changes = [] if override_rate is not None and not consumer else [start for start, _ in REFERENSRANTA_HISTORY if first_day < start <= last_day]
  periods: list[LatePaymentInterestPeriod] = []
  start = first_day
  for next_start in [*changes, _add_days(last_day, 1)]:
    end = _add_days(next_start, -1)
    periods.append(LatePaymentInterestPeriod(start, end, _days_between(start, end) + 1, get_annual_interest_rate(start, override_rate, consumer)))
    start = next_start
  return periods


def calculate_late_payment_interest(
  overdue_amount: Number, due_date: str, as_of_date: str, override_rate: Number | None = None, consumer: bool = False
) -> LatePaymentInterestResult:
  """The interest on an amount paid late, or still unpaid, on `as_of_date`; amount and days are 0 when it is not late.
  Raises on a negative overdue amount (almost always a bug in the caller)."""
  amount = to_double(overdue_amount)
  if amount < 0:
    raise ValueError("overdueAmount must be non-negative")

  days = _days_between(due_date, as_of_date)
  if days <= 0 or amount == 0:
    return LatePaymentInterestResult(rate=get_annual_interest_rate(due_date, override_rate, consumer), amount=from_double(0.0), from_date=due_date, days=0)

  periods = _split_into_rate_periods(_add_days(due_date, 1), as_of_date, override_rate, consumer)
  raw = 0.0
  for period in periods:
    raw += amount * to_double(period.rate) * (period.days / 365)
  return LatePaymentInterestResult(rate=periods[-1].rate, amount=round_ore(raw), from_date=due_date, days=days, periods=periods)
