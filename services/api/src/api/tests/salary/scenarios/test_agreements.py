"""Area c of the payroll scenario catalogue, kollektivavtal scenarios (port of Accounted's
src/lib/salary/__tests__/scenarios/agreements.test.ts; agreements_scenarios.py holds the data and the sources).

Premium scenarios run compute_premium_lines on the rules' engine encodings, priced from premium_pay_basis as
api.salary.run_calculation prices them. The comparison is per agreement rule: hours exactly, amounts within the rounding
the agreements leave open (amount_tolerance). Agreement sick pay from day 15 is todo; the karens comparisons run today.
"""

from typing import Any

import pytest
from api.money import round_ore_double
from api.salary import calculation_engine
from api.salary.shift_premium_engine import compute_premium_lines, premium_pay_basis
from api.tax import service as tax
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.owner_fakes import is_swedish_holiday_iso
from api.tests.salary.scenarios.agreements_scenarios import (
  AGREEMENT_SCENARIOS,
  AgreementRule,
  AgreementScenario,
  KarensCompareExpected,
  KarensCompareInputs,
  PremiumExpected,
  PremiumInputs,
)
from api.tests.salary.scenarios.catalogue import scenario_params
from api.tests.salary.scenarios.formulas import minutes
from api.tests.salary.scenarios.harness import run_payslip

EMPLOYEE_ID = "scenario-employee"


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax, "is_swedish_holiday_iso", is_swedish_holiday_iso)


@pytest.fixture(autouse=True)
def _plaintext_personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(calculation_engine, "decrypt_personnummer", lambda value: value)


def engine_rows(rule: AgreementRule) -> list[dict[str, Any]]:
  """The rule's shift_premium_rules rows: one per window, `<rule id>#<n>`."""
  enc = rule.engine
  if enc is None:
    return []
  return [
    {
      "id": f"{rule.id}#{n}",
      "company_id": "scenario-company",
      "name": rule.label,
      "applies_to_all_employees": True,
      "applies_to_employee_ids": [],
      "day_of_week": list(w.days),
      "start_time": w.start,
      "end_time": w.end,
      "amount_form": "sek_per_hour" if rule.form == "kr_per_hour" else rule.form,
      "premium_percent": rule.value if rule.form == "percent_of_hourly" else None,
      "monthly_divisor": rule.value if rule.form == "monthly_divisor" else None,
      "sek_per_hour": rule.value if rule.form == "kr_per_hour" else None,
      "hourly_divisor": enc.hourly_divisor if rule.form == "percent_of_hourly" else None,
      "valid_from": rule.valid_from,
      "valid_to": rule.valid_to,
      "item_type": enc.item_type,
      "priority": enc.priority,
      "is_active": True,
    }
    for n, w in enumerate(enc.windows)
  ]


def shift_hours(start: str, end: str) -> float:
  """Worked hours of a shift; an end at or before the start runs past midnight."""
  s, e = minutes(start), minutes(end)
  return ((e + 24 * 60 if e <= s else e) - s) / 60


def amount_tolerance(hours: float) -> float:
  """The agreements prescribe no rounding. The expectation rounds the rate per hour to öre and then the line (up to
  0,5 öre per hour plus 0,5 öre); the engine multiplies first and rounds once (0,5 öre)."""
  return 0.005 * hours + 0.01


type PerRule = dict[str, tuple[float, float]]


def add(into: PerRule, rule: str, hours: float, amount: float) -> None:
  had_hours, had_amount = into.get(rule, (0, 0))
  into[rule] = (round_ore_double(had_hours + hours), round_ore_double(had_amount + amount))


def run_premium(inputs: PremiumInputs, expected: PremiumExpected) -> None:
  pay = premium_pay_basis(
    {
      "salary_type": "monthly",
      "hourly_rate": None,
      "monthly_salary": inputs.monthly_salary,
      "employment_degree": 100,
      "hours_per_week": inputs.hours_per_week,
    }
  )
  lines = compute_premium_lines(
    employee_id=EMPLOYEE_ID,
    base_hourly_rate=pay.hourly_rate,
    monthly_salary=pay.monthly_salary,
    worked_days=[{"work_date": sh.date, "hours": shift_hours(sh.start, sh.end), "start_time": sh.start, "end_time": sh.end} for sh in inputs.shifts],
    rules=[row for rule in inputs.rules for row in engine_rows(rule)],
  )
  actual: PerRule = {}
  for li in lines:
    add(actual, li["sourceRuleId"].split("#")[0], li["hours"], li["amount"])

  by_id = {r.id: r for r in inputs.rules}
  want: PerRule = {}
  for line in expected.lines:
    rule = by_id[line.rule]
    if rule.engine is None:
      # The timlön of an overtime hour is pay for the hour, not a premium.
      assert rule.kind == "overtime_hourly_pay", f"{line.rule} has no engine encoding"
      continue
    add(want, line.rule, line.hours, line.amount)

  # The same rules (one the agreement does not pay on these hours, such as OB on overtime, must not appear), the same
  # hours, amounts within rounding.
  assert sorted(actual) == sorted(want)
  for rule_id, (hours, amount) in want.items():
    engine_hours, engine_amount = actual[rule_id]
    assert engine_hours == hours, f"{rule_id} hours"
    assert abs(engine_amount - amount) <= amount_tolerance(hours), f"{rule_id}: engine {engine_amount} kr, agreement {amount} kr"
  for np in expected.not_paid:
    if not any(line.rule == np.rule for line in expected.lines):
      assert np.rule not in actual, f"{np.rule}: {np.reason}"


def run_karens_compare(inputs: KarensCompareInputs, expected: KarensCompareExpected) -> None:
  run = run_payslip(inputs.payslip)
  deduction = -sum(li["amount"] for li in run.absence["lineItems"] if li["item_type"] in ("sick_karens", "sick_day2_14"))
  assert abs(expected.teknik - expected.almega) <= 0.01
  assert abs(deduction - expected.teknik) <= expected.tolerance_sek
  assert abs(deduction - expected.almega) <= expected.tolerance_sek


class TestKollektivavtalScenarios:
  @pytest.mark.parametrize("scenario", scenario_params(AGREEMENT_SCENARIOS))
  def test_scenario(self, scenario: AgreementScenario) -> None:
    match scenario.inputs, scenario.expected:
      case PremiumInputs() as inputs, PremiumExpected() as expected:
        run_premium(inputs, expected)
      case KarensCompareInputs() as inputs, KarensCompareExpected() as expected:
        run_karens_compare(inputs, expected)
      case _:
        raise AssertionError(f"{scenario.id}: no runner for agreement sick pay from day 15")
