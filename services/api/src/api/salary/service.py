"""Salary services other modules import: the ported functions re-exported from their submodules, and stubs for the
parts not ported yet (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BeforeValidator

from api.common.port_stub import PortStub
from api.salary.jamkning_rules import JamkningIssue, validate_jamkning
from api.salary.payment.bank_account import (
  BankIssue,
  lookup_bic_by_bank_name,
  lookup_bic_by_clearing,
  normalize_bank_number,
  payee_account_parts,
  resolve_domestic_bank_account,
  validate_employee_bank_account,
)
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


@dataclass(frozen=True, slots=True)
class PayslipLinkEmail:
  subject: str
  html: str
  text: str


def build_payslip_link_email(
  *, employee_first_name: str, company_name: str, period_year: int, period_month: int, payment_date: str, url: str
) -> PayslipLinkEmail:
  """The payslip link mail (Swedish, no salary data, no attachment: just the secure link)."""
  raise PortStub("src/lib/salary/payslips/email-template.ts:buildPayslipLinkEmail")


def _salary_calculation_policy(value: Any) -> Any:
  raise PortStub("src/lib/salary/calculation-policy.ts:SalaryCalculationPolicySchema")


# src/lib/salary/calculation-policy.ts:SalaryCalculationPolicySchema: a strict object of the payroll conventions with
# their defaults. Validating a value raises PortStub until salary ports it.
type SalaryCalculationPolicySchema = Annotated[dict[str, Any], BeforeValidator(_salary_calculation_policy)]


def generate_ku10_xml(company: Any, employees: list[Any]) -> str:
  """The KU10 kontrolluppgift file (Skatteverket KU 12.0 XSD) for the company and its employees."""
  raise PortStub("src/lib/salary/ku/ku10-generator.ts:generateKU10Xml")


def generate_agi_xml(company: Any, employees: list[Any], totals: Any, is_correction: bool = False) -> str:
  """The AGI arbetsgivardeklaration XML for one period."""
  raise PortStub("src/lib/salary/agi/xml-generator.ts:generateAGIXml")






