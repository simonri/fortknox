"""Finansiell leasing hos leasetagaren, K3 20.5-20.11 (src/lib/bokslut/leasing/__tests__/finance-lease.test.ts)."""

from decimal import Decimal
from typing import Any

from api.closing.finance_lease_schedule import FinanceLease, LeaseAccounts, initial_recognition_lines, lease_schedule, lease_year, year_end_lines

type Lines = list[dict[str, Any]]

ACCOUNTS = LeaseAccounts(
  asset="1227",
  accumulated_depreciation="1229",
  liability="2399",
  accrued_interest="2960",
  lease_cost="5220",
  interest="8419",
  depreciation="7836",
)


def lease(**overrides: Any) -> FinanceLease:
  """Three annual payments of 40 000 in arrears at 10 %: nuvärde 99 474,08."""
  terms: dict[str, Any] = {
    "id": "l1",
    "name": "Grävmaskin",
    "start_date": "2026-01-01",
    "fair_value": Decimal(100_000),
    "payment": Decimal(40_000),
    "number_of_payments": 3,
    "periods_per_year": 1,
    "payments_in_advance": False,
    "guaranteed_residual": Decimal(0),
    "annual_rate_percent": Decimal(10),
    "direct_costs": Decimal(0),
    "useful_life_months": 60,
    "ownership_transfers": False,
  }
  return FinanceLease(**terms | overrides)


def net(lines: Lines, account: str | None = None) -> Decimal:
  return sum((line["debit_amount"] - line["credit_amount"] for line in lines if account in (None, line["account_number"])), Decimal(0))


def test_recognises_the_lower_of_verkligt_varde_and_the_nuvarde_and_amortises_it_by_the_effective_interest_method() -> None:
  schedule = lease_schedule(lease())
  assert schedule.present_value == schedule.initial_liability == Decimal("99474.08")
  assert [(row["date"], row["interest"], row["amortisation"], row["liability"]) for row in schedule.rows] == [
    ("2027-01-01", Decimal("9947.41"), Decimal("30052.59"), Decimal("69421.49")),
    ("2028-01-01", Decimal("6942.15"), Decimal("33057.85"), Decimal("36363.64")),
    ("2029-01-01", Decimal("3636.36"), Decimal("36363.64"), 0),
  ]


def test_takes_the_verkligt_varde_when_it_is_lower_at_the_rate_that_amortises_it_to_zero() -> None:
  schedule = lease_schedule(lease(fair_value=Decimal(95_000)))
  assert schedule.initial_liability == 95_000
  assert schedule.rate_per_period > 0.1
  assert schedule.rows[-1]["liability"] == 0
  assert sum(row["interest"] for row in schedule.rows) == 120_000 - 95_000


def test_adds_direct_costs_to_the_asset_only_and_depreciates_over_the_lease_term_unless_ownership_passes() -> None:
  costly = lease(direct_costs=Decimal(2_000))
  schedule = lease_schedule(costly)
  assert schedule.initial_asset == Decimal("101474.08")
  assert schedule.depreciation_months == 36
  assert lease_schedule(lease(ownership_transfers=True)).depreciation_months == 60
  lines = initial_recognition_lines(costly, schedule, ACCOUNTS, "6550")
  assert net(lines) == 0
  assert (net(lines, "1227"), net(lines, "2399"), net(lines, "6550")) == (Decimal("101474.08"), Decimal("-99474.08"), -2_000)


def test_charges_each_year_the_interest_of_the_liability_during_it_accrued_not_paid() -> None:
  held = lease()
  schedule = lease_schedule(held)
  first = lease_year(held, schedule, "2026-01-01", "2026-12-31")
  # No payment falls in 2026, but the year carries the full first period's interest.
  assert first.payments == 0
  assert first.interest_expense == first.accrued_interest == Decimal("9947.41")
  assert first.closing_liability == Decimal("99474.08")
  assert first.due_within_one_year == Decimal("30052.59")
  # 99 474,08 over 36 months, 12 of them.
  assert first.depreciation == Decimal("33158.03")
  lines = year_end_lines(held, first, ACCOUNTS, Decimal(0))
  assert (net(lines), net(lines, "8419"), net(lines, "2960")) == (0, Decimal("9947.41"), Decimal("-9947.41"))

  second = lease_year(held, schedule, "2027-01-01", "2027-12-31")
  lines = year_end_lines(held, second, ACCOUNTS, first.accrued_interest)
  assert (net(lines), net(lines, "5220"), net(lines, "2399")) == (0, -40_000, Decimal("30052.59"))
  assert net(lines, "8419") == second.interest_expense == Decimal("6942.15")


def test_handles_monthly_payments_in_advance_across_a_broken_financial_year_depreciating_to_zero() -> None:
  held = lease(payment=Decimal(3_000), number_of_payments=36, periods_per_year=12, payments_in_advance=True, start_date="2026-03-01")
  schedule = lease_schedule(held)
  assert schedule.rows[0]["interest"] == schedule.rows[-1]["liability"] == 0
  accrued = depreciated = Decimal(0)
  for start in range(2025, 2029):
    year = lease_year(held, schedule, f"{start}-07-01", f"{start + 1}-06-30")
    assert net(year_end_lines(held, year, ACCOUNTS, accrued)) == 0
    accrued = year.accrued_interest
    depreciated += year.depreciation
  assert depreciated == schedule.initial_asset
