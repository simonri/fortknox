"""Salary services. Stubs for the parts other modules need before salary is ported (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class JamkningIssue:
  field: Literal["jamkning_valid_from", "jamkning_valid_to"]
  message: str


@dataclass(frozen=True, slots=True)
class BankIssue:
  field: Literal["clearing_number", "bank_account_number"]
  code: Literal["clearing_format", "account_format", "account_required", "clearing_required"]
  message: str


def validate_jamkning(fields: Any) -> list[JamkningIssue]:
  raise PortStub("src/lib/salary/jamkning-rules.ts:validateJamkning")


def validate_employee_bank_account(clearing_raw: str | None, account_raw: str | None) -> list[BankIssue]:
  raise PortStub("src/lib/salary/payment/bank-account.ts:validateEmployeeBankAccount")


def _salary_calculation_policy(value: Any) -> Any:
  raise PortStub("src/lib/salary/calculation-policy.ts:SalaryCalculationPolicySchema")


# src/lib/salary/calculation-policy.ts:SalaryCalculationPolicySchema: a strict object of the payroll conventions with
# their defaults. Validating a value raises PortStub until salary ports it.
type SalaryCalculationPolicySchema = Annotated[dict[str, Any], BeforeValidator(_salary_calculation_policy)]
