"""src/lib/invoices/late-payment-interest.ts (invoicing.api.07): statutory late-payment interest (dröjsmålsränta) per
Räntelagen §6.

The default rate is Riksbankens referensränta + 8 percentage points, applied as simple annual interest on the overdue
amount over the days the invoice has been overdue:

  interest = overdueAmount × annualRate × overdueDays / 365

365 days, not 360 (Swedish practice; Skatteverket's and Kronofogden's calculators). A company override
(`company_settings.reminder_interest_rate_override`) is applied as the rate itself, not referensränta + override.

The math runs in the doubles the TS used and rounds with `Math.round(x * 100) / 100` (js_round2); rates come back as
the Decimal of that double (0.025 + 0.08 is 0.10500000000000001, as in the TS).
"""

import math
from dataclasses import dataclass
from decimal import Decimal

from api.common.pdf.number_text import js_date_parse_ms
from api.common.port_stub import PortStub
from api.money import Number, from_double, js_round2, to_double

REFERENSRANTA_HISTORY: tuple[tuple[str, float], ...] = (
  ("2022-01-01", 0.0),
  ("2022-07-01", 0.005),
  ("2023-01-01", 0.025),
  ("2023-07-01", 0.035),
  ("2024-01-01", 0.04),
  ("2024-07-01", 0.0425),
  ("2025-01-01", 0.0375),
  ("2025-07-01", 0.0325),
  ("2026-01-01", 0.025),
)
"""Riksbankens referensränta, each rate effective from its date until the next entry, ascending. Source:
https://www.riksbank.se/sv/statistik/rantor-och-valutakurser/referensranta/ (set on January 1 and July 1; update the
table when Riksbanken publishes a new rate)."""

LATE_PAYMENT_PREMIUM = 0.08
"""8 procentenheter per Räntelagen §6."""


def _referensranta_at(day: str) -> float:
  for start, rate in reversed(REFERENSRANTA_HISTORY):
    if day >= start:
      return rate
  return REFERENSRANTA_HISTORY[0][1]


def get_referensranta_at(day: str) -> Decimal:
  """The referensränta effective on `day` (YYYY-MM-DD) as a fraction; the earliest entry before the table starts."""
  return from_double(_referensranta_at(day))


def has_referensranta_for(day: str) -> bool:
  """True when the table holds the row for the calendar half-year `day` (YYYY-MM-DD) falls in (Räntelagen 9 §)."""
  raise PortStub("src/lib/invoices/late-payment-interest.ts:hasReferensrantaFor")


def _annual_rate(from_date: str, override_rate: Number | None) -> float:
  if override_rate is not None:
    return to_double(override_rate)
  return _referensranta_at(from_date) + LATE_PAYMENT_PREMIUM


def get_annual_interest_rate(from_date: str, override_rate: Number | None = None) -> Decimal | Number:
  """The statutory annual rate for a from-date (the due date), or the override as given (0 included)."""
  if override_rate is not None:
    return override_rate
  return from_double(_annual_rate(from_date, None))


@dataclass(frozen=True, slots=True)
class LatePaymentInterestResult:
  rate: Decimal | Number
  """Annual rate actually applied (a fraction, 0.115 = 11.5%)."""
  amount: Decimal
  """Interest in SEK, rounded to 2 decimals."""
  from_date: str
  """Start date of the calculation (= the due date)."""
  days: int
  """Overdue days, 0 when not overdue."""


def _days_between(from_day: str, to_day: str) -> int:
  """Whole days from `from_day` to `to_day` at UTC midnight; 0 when `to_day <= from_day` or either is unreadable."""
  from_ms = js_date_parse_ms(f"{from_day}T00:00:00Z")
  to_ms = js_date_parse_ms(f"{to_day}T00:00:00Z")
  if from_ms is None or to_ms is None:
    return 0
  diff = math.floor((to_ms - from_ms) / 86_400_000)
  return diff if diff > 0 else 0


def calculate_late_payment_interest(overdue_amount: Number, due_date: str, as_of_date: str, override_rate: Number | None = None) -> LatePaymentInterestResult:
  """The rate applied, the rounded interest, the from-date (= due_date) and the overdue days; amount and days are 0
  when the invoice is not yet overdue. Raises on a negative overdue amount (almost always a bug in the caller)."""
  amount = to_double(overdue_amount)
  if amount < 0:
    raise ValueError("overdueAmount must be non-negative")

  days = _days_between(due_date, as_of_date)
  rate = get_annual_interest_rate(due_date, override_rate)

  if days <= 0 or amount == 0:
    return LatePaymentInterestResult(rate=rate, amount=from_double(0.0), from_date=due_date, days=0)

  raw = amount * _annual_rate(due_date, override_rate) * (days / 365)
  return LatePaymentInterestResult(rate=rate, amount=js_round2(raw), from_date=due_date, days=days)
