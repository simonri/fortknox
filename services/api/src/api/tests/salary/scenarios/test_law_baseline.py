"""Area a of the payroll scenario catalogue, the law baseline, run against the engine (port of Accounted's
src/lib/salary/__tests__/scenarios/law-baseline.test.ts; law_baseline_scenarios.py holds the data and the sources).

The scenarios carry plaintext personnummer; decryption is the identity, so the engine's age tiers read them."""

import pytest
from api.salary import calculation_engine
from api.salary.declared_avgifter import DeclaredAvgifterParams, compute_declared_avgifter
from api.salary.vacation_days_pay import ProcentregelnDayValue, procentregeln_day_value
from api.tax import service as tax
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.owner_fakes import is_swedish_holiday_iso
from api.tests.salary.scenarios.catalogue import scenario_params
from api.tests.salary.scenarios.harness import PayslipExpected, PayslipInputs, actual_for, run_payslip
from api.tests.salary.scenarios.law_baseline_scenarios import (
  LAW_SCENARIOS,
  DeclaredAvgifterExpected,
  DeclaredAvgifterInputs,
  LawScenario,
  ProcentregelnDayValueExpected,
  ProcentregelnDayValueInputs,
)


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax, "is_swedish_holiday_iso", is_swedish_holiday_iso)


@pytest.fixture(autouse=True)
def _plaintext_personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(calculation_engine, "decrypt_personnummer", lambda value: value)


class TestLawBaselineScenarios:
  @pytest.mark.parametrize("scenario", scenario_params(LAW_SCENARIOS))
  def test_scenario(self, scenario: LawScenario) -> None:
    match scenario.inputs, scenario.expected:
      case PayslipInputs() as inputs, PayslipExpected() as expected:
        assert actual_for(run_payslip(inputs), expected) == expected
      case ProcentregelnDayValueInputs() as inputs, ProcentregelnDayValueExpected() as expected:
        value = procentregeln_day_value(
          payment_date=inputs.payment_date,
          basis="calendar",
          employment_start=inputs.employment_start,
          employment_end=None,
          vacation_days_per_year=inputs.vacation_days_per_year,
          vacation_pay_rate=inputs.vacation_pay_rate,
          payslips=inputs.payslips,
        )
        assert isinstance(value, ProcentregelnDayValue), value
        assert value.per_day == expected.per_day
      case DeclaredAvgifterInputs() as inputs, DeclaredAvgifterExpected() as expected:
        declared = compute_declared_avgifter(list(inputs.rows), DeclaredAvgifterParams(standard_rate=0.3142, youth_cap=25000, vaxa_cap=None))
        assert DeclaredAvgifterExpected(declared.total_underlag, declared.total_amount) == expected
      case _:
        raise AssertionError(f"{scenario.id}: no runner for {scenario.kind}")
