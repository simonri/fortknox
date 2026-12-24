"""Golden parity of the arbetsgivaravgiftsunderlag (recorded by docs/port/tools/parity/record_salary_api11.py)."""

from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from api.common.js_json import to_js_value
from api.money import from_double
from api.salary.avgifter_basis import build_avgifter_basis
from api.tests.parity.conftest import ParityFixture


def _camel(name: str) -> str:
  head, *rest = name.split("_")
  return head + "".join(part.capitalize() for part in rest)


def _wire(value: Any) -> Any:
  if isinstance(value, dict):
    return {_camel(k): _wire(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_wire(v) for v in value]
  return from_double(value) if isinstance(value, float) else value


def test_avgifter_basis(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/avgifter_basis.expected.json.gz")
  assert sum(len(case.result["rows"]) for case in fixture.cases) > 300

  def call(rows: list[dict[str, Any]], year: int) -> Any:
    roster = []
    for row in rows:
      run = dict(row["salary_run"])
      roster.append({**{k: v for k, v in row.items() if k != "salary_run"}, "run_id": run.pop("id"), **run})
    return _wire(asdict(build_avgifter_basis(roster, year)))

  assert_parity(call, fixture, args=lambda args: to_js_value(list(args)))
