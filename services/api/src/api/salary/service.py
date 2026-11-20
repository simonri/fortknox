"""Salary services other modules import: the ported functions re-exported from their submodules, and stubs for the
parts not ported yet (PLAN 4.10)."""

from typing import Annotated, Any

from pydantic import BeforeValidator

from api.common.port_stub import PortStub
from api.salary.jamkning_rules import JamkningIssue, validate_jamkning
from api.salary.ku10_generator import generate_ku10_xml
from api.salary.payment.bank_account import (
  BankIssue,
  lookup_bic_by_bank_name,
  lookup_bic_by_clearing,
  normalize_bank_number,
  payee_account_parts,
  resolve_domestic_bank_account,
  validate_employee_bank_account,
)
from api.salary.payslips.email_template import PayslipLinkEmail, build_payslip_link_email
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer

__all__ = [
  "BankIssue",
  "JamkningIssue",
  "PayslipLinkEmail",
  "SalaryCalculationPolicySchema",
  "build_payslip_link_email",
  "decrypt_personnummer",
  "encrypt_personnummer",
  "generate_agi_xml",
  "generate_ku10_xml",
  "lookup_bic_by_bank_name",
  "lookup_bic_by_clearing",
  "normalize_bank_number",
  "payee_account_parts",
  "resolve_domestic_bank_account",
  "validate_employee_bank_account",
  "validate_jamkning",
]


def _salary_calculation_policy(value: Any) -> Any:
  raise PortStub("src/lib/salary/calculation-policy.ts:SalaryCalculationPolicySchema")


# src/lib/salary/calculation-policy.ts:SalaryCalculationPolicySchema: a strict object of the payroll conventions with
# their defaults. Validating a value raises PortStub until salary ports it.
type SalaryCalculationPolicySchema = Annotated[dict[str, Any], BeforeValidator(_salary_calculation_policy)]


def generate_agi_xml(company: Any, employees: list[Any], totals: Any, is_correction: bool = False) -> str:
  """The AGI arbetsgivardeklaration XML for one period."""
  raise PortStub("src/lib/salary/agi/xml-generator.ts:generateAGIXml")
