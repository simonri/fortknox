"""Golden parity of the days off a short week gives and of the semesterlön för rörliga lönedelar (recorded by
docs/port/tools/parity/record_salary_variable_vacation_pay.py)."""

from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from api.salary.vacation_net_days import days_off_per_year, paid_days_as_days_off, paid_days_per_day_off
from api.salary.variable_vacation_pay import (
  VariablePayRun,
  paid_with_salary_issue,
  payslip_variable_vacation_pay,
  summarize_payslip,
  unpaid_variable_vacation_pay_at_year_end,
)
from api.tests.parity.conftest import ParityFixture
from api.tests.parity.salary.test_parity_salary_vacation_liability import _camel_wire, _js_args, _snake_keys, _wire

type Load = Callable[[str], ParityFixture]
type Check = Callable[..., None]


def _runs(given: dict[str, Any]) -> dict[str, Any]:
  return {**_snake_keys(given), "runs": [VariablePayRun(**_snake_keys(run)) for run in given["runs"]]}


def test_vacation_net_days(parity_fixture: Load, assert_parity: Check) -> None:
  for name, port in (
    ("vacation_days_off_per_year", days_off_per_year),
    ("vacation_paid_days_per_day_off", paid_days_per_day_off),
    ("vacation_paid_days_as_days_off", paid_days_as_days_off),
  ):

    def call(paid_days: float, other: Any, port: Callable[[float, Any], float] = port) -> Any:
      return _wire(port(paid_days, other))

    assert_parity(call, parity_fixture(f"salary/{name}.expected.json.gz"), args=_js_args)


def test_summarize_payslip(parity_fixture: Load, assert_parity: Check) -> None:
  fixture = parity_fixture("salary/summarize_payslip.expected.json.gz")
  assert all(sum(case.result[key] != 0 for case in fixture.cases) > 50 for key in ("variablePay", "payout", "paidWithSalary"))
  assert_parity(lambda given: _camel_wire(summarize_payslip(**_snake_keys(given))), fixture, args=_js_args)


def test_paid_with_salary_issue(parity_fixture: Load, assert_parity: Check) -> None:
  def call(given: dict[str, Any]) -> Any:
    issue = paid_with_salary_issue(**_snake_keys(given))
    if issue is None:
      return None
    return _wire(asdict(issue)) if issue.reason == "above_own" else {"reason": issue.reason}

  fixture = parity_fixture("salary/paid_with_salary_issue.expected.json.gz")
  reasons = [case.result and case.result["reason"] for case in fixture.cases]
  assert min(reasons.count(reason) for reason in (None, "not_sammaloneregeln", "not_positive", "above_own")) > 40
  assert_parity(call, fixture, args=_js_args)


def test_payslip_variable_vacation_pay(parity_fixture: Load, assert_parity: Check) -> None:
  def call(given: dict[str, Any]) -> Any:
    result = payslip_variable_vacation_pay(**_runs(given))
    return {**_camel_wire(result), "owed": _camel_wire(result.owed)}

  fixture = parity_fixture("salary/payslip_variable_vacation_pay.expected.json.gz")
  assert sum(case.result["owed"]["unpaid"] > 0 for case in fixture.cases) > 200
  assert_parity(call, fixture, args=_js_args)


def test_unpaid_variable_vacation_pay_at_year_end(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(
    lambda given: _camel_wire(unpaid_variable_vacation_pay_at_year_end(**_runs(given))),
    parity_fixture("salary/unpaid_variable_vacation_pay.expected.json.gz"),
    args=_js_args,
  )
