"""Golden parity of the pay of vacation days taken and of the semesterlöneskuld's days, procentregeln values and verifikat
(recorded by docs/port/tools/parity/record_salary_vacation_liability.py)."""

import re
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from api.common.js_json import to_js_value
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key
from api.money import from_double
from api.salary.procentregeln_liability import ProcentregelnLiabilityValue, procentregeln_liability_sek, procentregeln_liability_value
from api.salary.vacation_days_pay import (
  ProcentregelnBasisPayslip,
  ProcentregelnDayValue,
  VacationDaysOff,
  VacationPayReason,
  derive_vacation_days_pay,
  procentregeln_day_value,
)
from api.salary.vacation_liability_days import vacation_liability_days
from api.salary.vacation_liability_plan import build_remeasure_plan
from api.tests.parity.conftest import ParityFixture

type Load = Callable[[str], ParityFixture]
type Check = Callable[..., None]


def _snake(name: str) -> str:
  return re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name).lower()


def _camel(name: str) -> str:
  head, *rest = name.split("_")
  return head + "".join(part.capitalize() for part in rest)


def _snake_keys(value: dict[str, Any]) -> dict[str, Any]:
  return {_snake(k): v for k, v in value.items()}


def _wire(value: Any) -> Any:
  if isinstance(value, dict):
    return {k: _wire(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_wire(v) for v in value]
  return from_double(value) if isinstance(value, float) else value


def _camel_wire(value: Any) -> Any:
  return {_camel(k): _wire(v) for k, v in asdict(value).items()}


def _js_args(args: list[Any]) -> list[Any]:
  return list(to_js_value(list(args)))


def _payslips(rows: list[dict[str, Any]]) -> list[ProcentregelnBasisPayslip]:
  return [ProcentregelnBasisPayslip(**_snake_keys(row)) for row in rows]


def _branded(value: Any) -> Any:
  """The recorded reasons say Accounted where a person reads Fortknox (PLAN §1 decision 2)."""
  if isinstance(value, dict):
    return {k: _branded(v) for k, v in value.items()}
  return value.replace("Accounted", "Fortknox") if isinstance(value, str) else value


def test_vacation_days_pay(parity_fixture: Load, assert_parity: Check) -> None:
  def call(given: dict[str, Any]) -> Any:
    fields = _snake_keys(given)
    value = fields.pop("procentregeln_day_value", None)
    if value is not None:
      known = value.pop("known")
      value = ProcentregelnDayValue(**_snake_keys(value)) if known else VacationPayReason(**value["reason"])
    fields["days"] = VacationDaysOff(**_snake_keys(fields["days"]))
    result = derive_vacation_days_pay(**fields, procentregeln_value=value)
    if isinstance(result, VacationPayReason):
      return {"ok": False, "reason": asdict(result)}
    rows = [
      {
        "kind": row.kind,
        "description": row.description,
        "amount": row.amount,
        "is_vacation_basis": row.is_deduction,
        "is_gross_deduction": row.is_deduction,
        "sort_order": row.sort_order,
      }
      for row in result.rows
    ]
    return {"ok": True, "rows": _wire(rows), "steps": _wire(result.steps)}

  assert_parity(call, parity_fixture("salary/vacation_days_pay.expected.json.gz"), args=_js_args)


def test_procentregeln_day_value(parity_fixture: Load, assert_parity: Check) -> None:
  recorded = parity_fixture("salary/procentregeln_day_value.expected.json.gz")
  fixture = replace(recorded, cases=[replace(case, result=_branded(case.result)) for case in recorded.cases])
  known = sum(case.result["known"] for case in fixture.cases)
  assert 100 < known < len(fixture.cases) - 100

  def call(given: dict[str, Any]) -> Any:
    value = procentregeln_day_value(**{**_snake_keys(given), "payslips": _payslips(given["payslips"])})
    return {"known": False, "reason": asdict(value)} if isinstance(value, VacationPayReason) else {"known": True, **_camel_wire(value)}

  assert_parity(call, fixture, args=_js_args)


def test_vacation_liability_days(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(
    lambda given: _wire(vacation_liability_days(**_snake_keys(given))), parity_fixture("salary/vacation_liability_days.expected.json.gz"), args=_js_args
  )


def test_procentregeln_liability_value(parity_fixture: Load, assert_parity: Check) -> None:
  def call(given: dict[str, Any]) -> Any:
    return _camel_wire(procentregeln_liability_value(**{**_snake_keys(given), "payslips": _payslips(given["payslips"])}))

  assert_parity(call, parity_fixture("salary/procentregeln_liability_value.expected.json.gz"), args=_js_args)


def test_procentregeln_liability_sek(parity_fixture: Load, assert_parity: Check) -> None:
  def call(days: Any, value: dict[str, Any], estimate: float) -> Any:
    return _camel_wire(procentregeln_liability_sek(days, ProcentregelnLiabilityValue(**_snake_keys(value)), estimate))

  assert_parity(call, parity_fixture("salary/procentregeln_liability_sek.expected.json.gz"), args=_js_args)


def test_remeasure_plan(parity_fixture: Load, assert_parity: Check) -> None:
  fixture = parity_fixture("salary/remeasure_plan.expected.json.gz")
  assert sum(not case.result["lines"] for case in fixture.cases) > 20

  def call(valuation: Any, spec: list[dict[str, Any]], booked: dict[str, float]) -> Any:
    # The recorded codes are digits of one length, which localeCompare and code points order alike.
    bags = sorted({"", *(dimensions_bag_key(coerce_dimensions_bag(row["default_dimensions"])) for row in valuation["rows"])})
    rows: Any = [_snake_keys(row) for row in spec]
    return _wire(build_remeasure_plan(valuation, rows, booked_2920=booked["booked2920"], booked_2940=booked["booked2940"], bag_order=bags.index))

  assert_parity(call, fixture, args=_js_args)
