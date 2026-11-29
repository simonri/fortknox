"""Golden parity of the salary.api.04 outputs (recorded by docs/port/tools/parity/record_salary_api04.py): the
löneväxling advisory calculator (its warnings are user-visible Swedish with JS number text) and the vacation day value
behind the semesterlöneskuld estimate. Both compute on the TS's doubles, so the recorded Decimal args are handed over
as doubles and the float results compared as the Decimal of their shortest digits."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.money import from_double, to_double
from api.salary.lonevaxling import calculate_lone_vaxling
from api.salary.semesterberedning import day_value_sek
from api.tests.parity.conftest import ParityFixture


def _doubles(value: Any) -> Any:
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return value


def _decimals(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_decimals(v) for v in value]
  return value


def _lone_vaxling(*args: Any) -> dict[str, Any]:
  result = calculate_lone_vaxling(*args)
  return _decimals(
    {
      "salaryReduction": result.salary_reduction,
      "pensionContribution": result.pension_contribution,
      "preReductionSalary": result.pre_reduction_salary,
      "postReductionSalary": result.post_reduction_salary,
      "savedAvgifter": result.saved_avgifter,
      "slpOnPension": result.slp_on_pension,
      "netEmployerSaving": result.net_employer_saving,
      "warnings": result.warnings,
      "steps": [{"label": s.label, "formula": s.formula, "input": s.input, "output": s.output} for s in result.steps],
    }
  )


def test_calculate_lone_vaxling(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(_lone_vaxling, parity_fixture("salary/calculate_lone_vaxling.expected.json.gz"), args=_doubles)


def test_day_value_sek(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(lambda emp: _decimals(day_value_sek(emp)), parity_fixture("salary/day_value_sek.expected.json.gz"), args=_doubles)
