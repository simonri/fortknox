"""Golden parity of the salary.api.06 outputs (recorded by docs/port/tools/parity/record_salary_api06.py): the payslip
data every payslip surface prints (buildPayslipData), and what the recalculate-draft-run support script shows
(inspectStoredPayslip, describeRow)."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.money import from_double, to_double
from api.salary.payslips.build_payslip_data import build_payslip_data
from api.salary.recalculate_draft_run import describe_row, inspect_stored_payslip
from api.tests.parity.conftest import ParityFixture


def _doubles(value: Any) -> Any:
  """Decimal args as the doubles the TS held."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return value


def _decimals(value: Any) -> Any:
  """A port's float results as the Decimal of the double's shortest digits."""
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_decimals(v) for v in value]
  return value


def test_build_payslip_data(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/build_payslip_data.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result["employerCost"] is None) > 100
  assert sum(1 for case in fixture.cases if case.result["deviationPeriodLabel"]) > 100
  assert_parity(lambda params: _decimals(build_payslip_data(**_doubles(params))), fixture)


def test_inspect_stored_payslip(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/inspect_stored_payslip.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result["flagged"]) > 60
  assert sum(1 for case in fixture.cases if case.result["resolutionError"]) > 20

  def call(rows: list[dict[str, Any]]) -> dict[str, Any]:
    inspection = inspect_stored_payslip(rows)
    return {"grossDeductions": inspection.gross_deductions, "flagged": inspection.flagged, "resolutionError": inspection.resolution_error}

  assert_parity(call, fixture)


def test_describe_row(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(describe_row, parity_fixture("salary/describe_row.expected.json.gz"))
