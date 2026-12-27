"""Finansiell leasing for a lessee under K3 kapitel 20, for a company that does not use the legal-entity relief of 20.29 (every
finansiellt leasingavtal treated as operationellt) (src/lib/bokslut/leasing/finance-lease.ts). Opt-in per company: the relief
is the default.

  20.5  At the start: an asset and a liability at the lower of the asset's verkliga värde and the nuvärde of the
        minimileaseavgifter (20.6), discounted at the implicit rate (20.7) or, when that cannot be determined, the marginal
        borrowing rate (20.8); direct costs of entering the lease are added to the asset.
  20.9  Each payment splits into interest and amortisation by the effective interest method, and each financial year carries
        the interest of the liability outstanding during it (accrued, not paid). Variable fees (20.10) are a cost when they
        arise.
  20.11 The asset is depreciated like an owned asset of its kind, over the lease term or the useful life if shorter, unless
        ownership will pass to the lessee with reasonable certainty.

Pure: the lease and the period come in, the schedule and the journal lines of the year come out. The year's payments are booked
on the leasing cost account; the year-end adjustment moves them to interest and amortisation, accrues the interest of the year,
and adds the depreciation. The asset register is not touched: the leased asset's depreciation is computed here, straight-line by
month.

Rates, discount factors and shares of a period are doubles, as Accounted computes them; every amount is a Decimal, rounded to
the öre where Accounted rounds."""

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, TypedDict

from api.closing.asset_disposal import voucher_line
from api.closing.plan_calendar import add_months_iso
from api.money import Number, round_ore, to_double

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class FinanceLease:
  id: str
  name: str
  # Leasingavtalets ingående, the first day of a month; also the first period's start.
  start_date: str
  # The asset's verkliga värde at the start (20.5).
  fair_value: Decimal
  # Fixed payment per period (minimileaseavgift, 20.6), excluding VAT, variable fees and service.
  payment: Decimal
  number_of_payments: int
  # 1, 2, 4 or 12.
  periods_per_year: int
  # Payments at the start of each period, the common Swedish lease, or at its end.
  payments_in_advance: bool
  # Restvärde guaranteed by the lessee, paid with the last payment (20.6).
  guaranteed_residual: Decimal
  # Annual implicit rate (20.7) or marginal borrowing rate (20.8), percent.
  annual_rate_percent: Decimal
  # Direct costs of entering the lease, added to the asset (20.5).
  direct_costs: Decimal
  # For 20.11 when shorter than the lease term or ownership passes.
  useful_life_months: int
  ownership_transfers: bool


class LeasePeriodRow(TypedDict):
  index: int
  # The payment's date.
  date: str
  payment: Decimal
  interest: Decimal
  amortisation: Decimal
  # After the payment.
  liability: Decimal
  # The months (from the lease start, end exclusive) over which this payment's interest accrued.
  accrual_from_month: int
  accrual_to_month: int


@dataclass(frozen=True, slots=True)
class LeaseSchedule:
  initial_asset: Decimal
  initial_liability: Decimal
  depreciation_months: int
  rows: list[LeasePeriodRow] = field(default_factory=list)
  present_value: Decimal = _ZERO
  # The effective rate per period on the recognised liability.
  rate_per_period: float = 0.0


def _ore(value: Number) -> Decimal:
  """round_ore, never a negative zero."""
  return round_ore(value) or _ZERO


def _total(values: Iterable[float]) -> float:
  """The doubles added left to right, as Array.reduce does; sum() compensates for the rounding."""
  total = 0.0
  for value in values:
    total += value
  return total


def _months_between(start: str, end: str) -> int:
  """Calendar months from the month of `start` to the month of `end`."""
  return (int(end[:4]) - int(start[:4])) * 12 + int(end[5:7]) - int(start[5:7])


def _present_value_at(lease: FinanceLease, rate: float) -> float:
  payment, residual = to_double(lease.payment), to_double(lease.guaranteed_residual)
  first = 0 if lease.payments_in_advance else 1
  value = _total(payment * math.pow(1 + rate, -(first + k)) for k in range(lease.number_of_payments))
  return value + residual * math.pow(1 + rate, -(first + lease.number_of_payments - 1))


def _effective_rate(lease: FinanceLease, stated_rate: float, liability: float) -> float:
  """The rate that amortises a liability recognised below the nuvärde to zero: higher than the stated one (20.9)."""
  low, high = stated_rate, stated_rate + 1
  for _ in range(200):
    middle = (low + high) / 2
    if _present_value_at(lease, middle) > liability:
      low = middle
    else:
      high = middle
  return (low + high) / 2


def lease_schedule(lease: FinanceLease) -> LeaseSchedule:
  months_per_period = 12 // lease.periods_per_year
  stated_rate = math.pow(1 + to_double(lease.annual_rate_percent) / 100, 1 / lease.periods_per_year) - 1
  present_value = _ore(_present_value_at(lease, stated_rate))
  initial_liability = _ore(min(lease.fair_value, present_value))
  rate = _effective_rate(lease, stated_rate, to_double(initial_liability)) if initial_liability < present_value else stated_rate

  rows: list[LeasePeriodRow] = []
  liability = initial_liability
  for k in range(lease.number_of_payments):
    last = k == lease.number_of_payments - 1
    due = _ore(lease.payment + (lease.guaranteed_residual if last else _ZERO))
    # In advance, the first payment carries no interest; every other payment pays the interest of the period before it.
    interest_free = lease.payments_in_advance and k == 0
    interest = _ZERO if interest_free else _ore(to_double(liability) * rate)
    amortisation = liability if last else _ore(due - interest)
    liability = _ore(liability - amortisation)
    paid_at_month = (k if lease.payments_in_advance else k + 1) * months_per_period
    rows.append(
      {
        "index": k,
        "date": add_months_iso(lease.start_date, paid_at_month),
        "payment": due,
        "interest": _ore(due - amortisation),
        "amortisation": amortisation,
        "liability": liability,
        "accrual_from_month": paid_at_month if interest_free else paid_at_month - months_per_period,
        "accrual_to_month": paid_at_month,
      }
    )

  term = lease.number_of_payments * months_per_period
  return LeaseSchedule(
    initial_asset=_ore(initial_liability + lease.direct_costs),
    initial_liability=initial_liability,
    depreciation_months=lease.useful_life_months if lease.ownership_transfers else min(term, lease.useful_life_months),
    rows=rows,
    present_value=present_value,
    rate_per_period=rate,
  )


@dataclass(frozen=True, slots=True)
class LeaseYear:
  # Payments made in the year: what the leasing cost account holds.
  payments: Decimal
  # Interest within the year's payments.
  interest_paid: Decimal
  # Interest the year carries (20.9), accrued by month.
  interest_expense: Decimal
  amortisation: Decimal
  depreciation: Decimal
  # Liability on balansdagen (excluding accrued interest) and its part due within a year (ÅRL 3 kap. 4 b §).
  closing_liability: Decimal
  due_within_one_year: Decimal
  # Interest accrued but not paid on balansdagen.
  accrued_interest: Decimal
  # Carrying amount of the asset on balansdagen.
  closing_asset: Decimal


def _accrued_months(row: LeasePeriodRow, start: float, end: int) -> tuple[float, int]:
  """How many of the months the payment's interest accrued over fall in [start, end), and how many they are."""
  span = row["accrual_to_month"] - row["accrual_from_month"]
  return max(0, min(row["accrual_to_month"], end) - max(row["accrual_from_month"], start)), span


def lease_year(lease: FinanceLease, schedule: LeaseSchedule, period_start: str, period_end: str) -> LeaseYear:
  """The lease's figures for the financial year [period_start, period_end], both month-aligned."""
  first_month = _months_between(lease.start_date, period_start)
  end_month = _months_between(lease.start_date, period_end) + 1

  def interest_between(rows: Sequence[LeasePeriodRow], start: float) -> Decimal:
    def part(row: LeasePeriodRow) -> float:
      overlap, span = _accrued_months(row, start, end_month)
      return to_double(row["interest"]) * (overlap / span if span > 0 else 0)

    return _ore(_total(part(row) for row in rows))

  def accumulated(months: int) -> Decimal:
    """Straight-line by month from the start (20.11 with kapitel 17)."""
    held = max(0, min(schedule.depreciation_months, months))
    if held >= schedule.depreciation_months:
      return schedule.initial_asset
    return _ore(to_double(schedule.initial_asset) / schedule.depreciation_months * held)

  in_year = [row for row in schedule.rows if period_start <= row["date"] <= period_end]
  paid = [row for row in schedule.rows if row["date"] <= period_end]
  unpaid = [row for row in schedule.rows if row["date"] > period_end]
  next_year_end = add_months_iso(period_end, 12)
  through = accumulated(end_month)
  return LeaseYear(
    payments=_sum(in_year, lambda row: row["payment"]),
    interest_paid=_sum(in_year, lambda row: row["interest"]),
    interest_expense=interest_between(schedule.rows, first_month),
    amortisation=_sum(in_year, lambda row: row["amortisation"]),
    depreciation=_ore(through - accumulated(first_month)),
    closing_liability=paid[-1]["liability"] if paid else schedule.initial_liability,
    due_within_one_year=_sum((row for row in unpaid if row["date"] <= next_year_end), lambda row: row["amortisation"]),
    # The part of unpaid periods that has already run.
    accrued_interest=interest_between(unpaid, -math.inf),
    closing_asset=_ore(schedule.initial_asset - through),
  )


def _sum(rows: Iterable[LeasePeriodRow], pick: Callable[[LeasePeriodRow], Decimal]) -> Decimal:
  return _ore(sum((pick(row) for row in rows), _ZERO))


def accrued_interest_at(lease: FinanceLease, schedule: LeaseSchedule, period_start: str) -> Decimal:
  """Interest accrued but not yet paid at the start of the financial year that begins on `period_start` (month-aligned): what
  2960 holds for the lease after the previous year-end adjustment."""
  boundary = _months_between(lease.start_date, period_start)

  def part(row: LeasePeriodRow) -> float:
    overlap, span = _accrued_months(row, -math.inf, boundary)
    return to_double(row["interest"]) * overlap / span if span > 0 else 0.0

  return _ore(_total(part(row) for row in schedule.rows if row["date"] >= period_start))


@dataclass(frozen=True, slots=True)
class LeaseAccounts:
  # 1217 Finansiellt leasade maskiner or 1227 Finansiellt leasade inventarier.
  asset: str
  # The asset's accumulated depreciation (1219, 1229).
  accumulated_depreciation: str
  # The lease liability; BAS has none of its own, so the company's (often 2399 Övriga långfristiga skulder).
  liability: str
  # 2960 Upplupna räntekostnader.
  accrued_interest: str
  # Where the year's payments were booked (5615 Leasing av personbilar, 5220 Hyra av inventarier ...).
  lease_cost: str
  # 8419 Övriga räntekostnader för långfristiga skulder, or the company's.
  interest: str
  # 7836 Avskrivningar på leasade tillgångar.
  depreciation: str


def _signed(account: str, amount: Decimal, description: str) -> list[dict[str, Any]]:
  """The line of an amount, + debit / - credit; none for zero."""
  value = _ore(amount)
  return [voucher_line(account, description, debit=max(_ZERO, value), credit=max(_ZERO, -value))] if value else []


def initial_recognition_lines(lease: FinanceLease, schedule: LeaseSchedule, accounts: LeaseAccounts, direct_cost_account: str) -> list[dict[str, Any]]:
  """The asset and liability at the start (20.5); direct costs already paid move from their account onto the asset."""
  return [
    *_signed(accounts.asset, schedule.initial_asset, f"Finansiellt leasingavtal {lease.name}"),
    *_signed(accounts.liability, -schedule.initial_liability, f"Leasingskuld {lease.name}"),
    *_signed(direct_cost_account, -lease.direct_costs, f"Direkta utgifter {lease.name}"),
  ]


def year_end_lines(lease: FinanceLease, year: LeaseYear, accounts: LeaseAccounts, opening_accrued_interest: Decimal) -> list[dict[str, Any]]:
  """The year-end adjustment: the payments booked as cost leave the lease cost account and become amortisation and paid
  interest, the year's interest is accrued against 2960 (the difference to the paid part), and the depreciation is added.
  `opening_accrued_interest` is what 2960 held for the lease at the start of the year. Balanced by construction."""
  accrual_change = _ore(year.accrued_interest - opening_accrued_interest)
  return [
    *_signed(accounts.lease_cost, -year.payments, f"Leasingavgifter {lease.name} till ränta och amortering"),
    *_signed(accounts.liability, year.amortisation, f"Amortering leasingskuld {lease.name}"),
    *_signed(accounts.interest, year.interest_paid + accrual_change, f"Ränta leasingskuld {lease.name}"),
    *_signed(accounts.accrued_interest, -accrual_change, f"Upplupen ränta leasingskuld {lease.name}"),
    *_signed(accounts.depreciation, year.depreciation, f"Avskrivning leasad tillgång {lease.name}"),
    *_signed(accounts.accumulated_depreciation, -year.depreciation, f"Avskrivning leasad tillgång {lease.name}"),
  ]
