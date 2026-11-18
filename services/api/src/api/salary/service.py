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


def encrypt_personnummer(personnummer: str) -> str:
  """AES-256-GCM ciphertext of a personnummer for storage, as hex iv + ciphertext + auth tag (the key is scrypt of
  PERSONNUMMER_ENCRYPTION_KEY; a dev-only key outside production)."""
  raise PortStub("src/lib/salary/personnummer.ts:encryptPersonnummer")


def decrypt_personnummer(encrypted: str) -> str:
  """The stored personnummer back to plaintext; a raw 12-digit value is returned as is. Raises on a value that does
  not decrypt (wrong key, tampered or not ciphertext)."""
  raise PortStub("src/lib/salary/personnummer.ts:decryptPersonnummer")
