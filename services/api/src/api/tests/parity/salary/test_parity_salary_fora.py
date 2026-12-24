"""Golden parity of Fora's monthly file and pay figure, the extra skatteavdrag and the late days' words (recorded by
docs/port/tools/parity/record_salary_api11.py)."""

from collections.abc import Callable
from typing import Any

import pytest
from api.common.js_json import to_js_value
from api.money import from_double
from api.salary.extra_tax import compute_extra_tax
from api.salary.fora.file import ForaEmployeeInput, build_fora_file
from api.salary.fora.pay import fora_pay_amount
from api.salary.late_days import late_days_suffix
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.parity.conftest import ParityFixture
from api.tests.salary.owner_fakes import is_swedish_holiday_iso

# The recorded names as localeCompare(..., 'sv') orders them. These tests have no database to ask:
# tests/salary/test_fora_file.py checks the order against the collation the service sorts by.
NAMES_IN_SWEDISH_ORDER = [
  " Bo ",
  "Ann Britt",
  "anna",
  "Anna-Lena",
  "É" * 41,
  "Ek",
  "hall",
  "Hall",
  "Kalle",
  "Lång" * 11,
  "Mc" * 25,
  "O'Neil",
  "Van Dam",
  "Vik",
  "von Essen",
  "Wik",
  "Zoë",
  "Åberg",
  "Åke",
  "Ärla",
  "Ärlig",
  "Öberg",
  "Örjan",
]


def _decimals(value: Any) -> Any:
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  return from_double(value) if isinstance(value, float) else value


def test_fora_file(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/fora_file.expected.json.gz")
  found = [{"FILE"} if case.result["ok"] else {issue["code"] for issue in case.result["issues"]} for case in fixture.cases]
  assert set.union(*found) == {"FILE", "FORA_ORG_NUMBER_MISSING", "FORA_ADDRESS_REQUIRED", "FORA_NO_CODED_EMPLOYEES", "FORA_NOTHING_IN_MONTH"}

  def call(input_: dict[str, Any]) -> Any:
    employees = [
      ForaEmployeeInput(
        id=e["id"],
        personnummer=e["personnummer"],
        first_name=e["firstName"],
        last_name=e["lastName"],
        address_line1=e["addressLine1"],
        postal_code=e["postalCode"],
        city=e["city"],
        fok_id=e["fokId"],
        fok_start_date=e["fokStartDate"],
        employment_start=e["employmentStart"],
        employment_end=e["employmentEnd"],
        pay=e["pay"],
      )
      for e in input_["employees"]
    ]
    return build_fora_file(
      org_number=input_["orgNumber"], year=input_["year"], month=input_["month"], employees=employees, name_key=NAMES_IN_SWEDISH_ORDER.index
    )

  assert_parity(call, fixture)


def test_fora_pay_amount(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(fora_pay_amount, parity_fixture("salary/fora_pay_amount.expected.json.gz"))


def test_extra_tax(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  def call(input_: dict[str, Any]) -> Any:
    result = compute_extra_tax(
      amount=input_["amount"],
      percentage=input_["percentage"],
      branch=input_["branch"],
      taxable_income=input_["taxableIncome"],
      gross_salary=input_["grossSalary"],
      net_deductions=input_["netDeductions"],
      statutory_tax=input_["statutoryTax"],
    )
    return _decimals({"extra": result.extra, "step": {**result.step, "input": _decimals(result.step["input"])} if result.step else None})

  assert_parity(call, parity_fixture("salary/extra_tax.expected.json.gz"), args=lambda args: to_js_value(list(args)))


def test_late_days_suffix(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)
  assert_parity(late_days_suffix, parity_fixture("salary/late_days_suffix.expected.json.gz"))
