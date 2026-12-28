"""Golden parity of the finansiella leasingavtal over their years and of the voucher of the transition to K3 with its opening
deferred tax (recorded by docs/port/tools/parity/record_closing_api15_leasing_transition.py)."""

from decimal import Decimal
from typing import Any

from api.closing.deferred_tax import deferred_tax_items
from api.closing.deferred_tax_rules import DeferredTaxBalances, TemporaryDifferenceInput, closing_deferred_tax, deferred_tax_posting
from api.closing.finance_lease_schedule import (
  FinanceLease,
  LeaseAccounts,
  accrued_interest_at,
  initial_recognition_lines,
  lease_schedule,
  lease_year,
  year_end_lines,
)
from api.closing.k3_transition_rules import K3_RELIEF_RULES, adjustment_errors, transition_lines
from api.money import js_math_round
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]

ACCOUNTS = LeaseAccounts(
  asset="1227",
  accumulated_depreciation="1229",
  liability="2399",
  accrued_interest="2960",
  lease_cost="5220",
  interest="8419",
  depreciation="7836",
)


def _net(lines: list[Row]) -> Decimal:
  return sum((line["debit_amount"] - line["credit_amount"] for line in lines), Decimal(0))


def test_the_finance_leases() -> None:
  def booked(terms: Row, periods: list[Row]) -> Row:
    lease = FinanceLease(**terms)
    schedule = lease_schedule(lease)
    years = []
    for period in periods:
      year = lease_year(lease, schedule, period["period_start"], period["period_end"])
      opening = accrued_interest_at(lease, schedule, period["period_start"])
      years.append({"year": _fields(year), "opening": opening, "lines": year_end_lines(lease, year, ACCOUNTS, opening)})
    figures = _fields(schedule)
    rate = int(js_math_round(figures.pop("rate_per_period") * 1e10))
    return {"schedule": figures, "rate": rate, "start": initial_recognition_lines(lease, schedule, ACCOUNTS, "6550"), "years": years}

  results = _check("finance_lease", booked)
  assert all(_net(result["start"]) == 0 and not any(_net(year["lines"]) for year in result["years"]) for result in results)
  assert all(result["schedule"]["rows"][-1]["liability"] == 0 for result in results)
  assert sum(result["schedule"]["initial_liability"] < result["schedule"]["present_value"] for result in results) > 100


def _fields(value: Any) -> Row:
  return {name: getattr(value, name) for name in value.__slots__}


def test_the_transition_voucher() -> None:
  def voucher(assessment: Row, deficit: Decimal, computed: list[Row], balances: Row, adjustments: list[Row]) -> Row:
    items = deferred_tax_items(assessment, deficit, computed=[TemporaryDifferenceInput(**difference) for difference in computed])
    posting = deferred_tax_posting(DeferredTaxBalances(**balances), closing_deferred_tax(items))
    lines = transition_lines(equity_account="2091", adjustments=adjustments, deferred_tax_lines=posting.lines)
    return {"items": items, "posting": _fields(posting), "errors": adjustment_errors(adjustments), "lines": lines}

  results = _check("transition_voucher", voucher)
  assert all(_net(result["lines"]) == 0 for result in results)
  errors = " ".join(error for result in results for error in result["errors"])
  assert all(words in errors for words in ("klass 1 och 2", "motkontot", "beräknas här", "35.16", "ange ett belopp", "beskriv justeringen"))
  assert {item["kind"] for result in results for item in result["items"]} == {"building", "loss_carryforward", "manual"}
  assert sum(result["posting"]["change"] < 0 for result in results) > 100


def test_the_relief_rules() -> None:
  _check("relief_rules", lambda: [{"code": code, "label": label} for code, label in K3_RELIEF_RULES.items()])
