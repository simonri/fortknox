"""Golden parity of the salary.api.10 outputs (recorded by docs/port/tools/parity/record_salary_api10.py): traktamente
and milersättning (amounts and the user-visible step texts), and the v1 worked-days request contract (success, the
parsed data as JSON text, and every issue's code, path and message, in order)."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.common.js_json import js_stringify, json_parse
from api.common.zod import safe_parse, zod_output
from api.money import from_double, to_double
from api.salary import traktamente, worked_days
from api.tests.parity.conftest import ParityFixture


def _doubles(value: Any) -> Any:
  """Recorded Decimal args as the doubles the TS held."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return value


def _decimals(value: Any) -> Any:
  """The port's float results as the Decimal of the double's shortest digits."""
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_decimals(v) for v in value]
  return value


def _traktamente(params: dict[str, Any]) -> Any:
  p = _doubles(params)
  return _decimals(
    traktamente.calculate_traktamente(
      trip_type=p["tripType"], days=p["days"], meals_provided=p["mealsProvided"], consecutive_months=p["consecutiveMonths"], config=p["config"]
    )
  )


def _mileage(params: dict[str, Any]) -> Any:
  p = _doubles(params)
  return _decimals(traktamente.calculate_mileage_allowance(mil=p["mil"], vehicle_type=p["vehicleType"], paid_per_mil=p["paidPerMil"], config=p["config"]))


def _api_worked_days_issues(name: str, body: str) -> dict[str, Any]:
  result = safe_parse(getattr(worked_days, name), json_parse(body))
  if result.success:
    return {"success": True, "data": js_stringify(zod_output(result.data)), "issues": []}
  assert result.error is not None
  return {"success": False, "data": None, "issues": [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]}


def test_calculate_traktamente(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/traktamente.expected.json.gz")
  assert sum(1 for case in fixture.cases if len(case.result["steps"]) == 3) > 100
  assert_parity(_traktamente, fixture)


def test_calculate_mileage_allowance(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/mileage_allowance.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result["taxable"] > 0) > 100
  assert_parity(_mileage, fixture)


def test_api_worked_days_schemas(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/api_worked_days_schemas.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result["success"]) >= 10
  assert_parity(_api_worked_days_issues, fixture)
