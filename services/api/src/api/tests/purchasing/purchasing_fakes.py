"""TS-behavior fakes for the owner stubs purchasing's routes reach (fake_if_stubbed: each applies only while the owner's
function is still a PortStub, so the cases run the real port once the owner lands)."""

import re
from typing import Any

import pytest
from api.money import to_double
from api.salary import service as salary_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text

# src/lib/salary/account-mapping.ts LINE_ITEM_ACCOUNTS (the entries purchasing reads).
_LINE_ITEM_ACCOUNTS = {"mileage_taxfree": "7331", "mileage_taxable": "7332", "expense_reimbursement": "2820"}


def get_line_item_account(item_type: str, employment_type: str = "employee") -> str:
  return _LINE_ITEM_ACCOUNTS[item_type]


class PayrollConfigMissingError(Exception):
  code = "SALARY_PAYROLL_CONFIG_MISSING"

  def __init__(self, year: int) -> None:
    super().__init__(f"Payroll rates for {year} are not loaded yet; payroll, trips and allowances dated {year} cannot be calculated until they are.")
    self.year = year


def _camel(name: str) -> str:
  return re.sub(r"_([a-z0-9])", lambda m: m.group(1).upper(), name)


# src/lib/salary/payroll-config.ts loadPayrollConfig: the row's columns as camelCase keys, numerics as JS numbers.
async def load_payroll_config(session: Any, year: int) -> dict[str, Any]:
  row = (await session.execute(text("SELECT * FROM salary_payroll_config WHERE config_year = :y"), {"y": year})).mappings().first()
  if row is None:
    raise PayrollConfigMissingError(year)
  out: dict[str, Any] = {}
  for key, value in row.items():
    if key in ("id", "created_at"):
      continue
    out[_camel(key)] = to_double(value) if value is not None and not isinstance(value, int | bool) else value
  out["avgifterReduced65plus"] = out.pop("avgifterReduced65Plus", out.get("avgifterReduced65plus"))
  return out


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, salary_service, "load_payroll_config", load_payroll_config)
  fake_if_stubbed(monkeypatch, salary_service, "get_line_item_account", get_line_item_account)
