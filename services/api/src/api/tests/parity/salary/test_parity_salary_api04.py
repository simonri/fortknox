"""Golden parity of the salary.api.04 output (recorded by docs/port/tools/parity/record_salary_api04.py): the vacation
day value behind the semesterlöneskuld estimate. It computes on the TS's doubles, so the recorded Decimal args are handed
over as doubles and the float results compared as the Decimal of their shortest digits."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.money import from_double, to_double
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


def test_day_value_sek(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(lambda *a: _decimals(day_value_sek(*a)), parity_fixture("salary/day_value_sek.expected.json.gz"), args=_doubles)
