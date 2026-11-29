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


def mask_personnummer(personnummer: str) -> str:
  """src/lib/salary/personnummer-format.ts maskPersonnummer: the digits' first eight then `-XXXX` (birth date
  visible, suffix hidden). Stub (PLAN 4.10), needed by invoicing.api.01 (lib/invoices/deduction-personnummer.ts)."""
  raise PortStub("src/lib/salary/personnummer-format.ts:maskPersonnummer")


def normalize_bank_number(value: str | None) -> str:
  """src/lib/salary/payment/bank-account.ts normalizeBankNumber: spaces and hyphens stripped ("8327-9" -> "83279").
  Stub (PLAN 4.10), needed by banking.api.06 (lib/payments/batch-service.ts)."""
  raise PortStub("src/lib/salary/payment/bank-account.ts:normalizeBankNumber")


def resolve_domestic_bank_account(clearing: str | None, account: str | None) -> dict[str, Any]:
  """src/lib/salary/payment/bank-account.ts resolveDomesticBankAccount, the one definition of a payable Swedish
  account: `{"ok": True, "clearing4", "account_digits"}` or `{"ok": False, "problem": "clearing_format" |
  "account_format"}`. Stub (PLAN 4.10), needed by banking.api.06 (lib/payments/supplier-payee.ts)."""
  raise PortStub("src/lib/salary/payment/bank-account.ts:resolveDomesticBankAccount")


def payee_account_parts(payee_name: str, clearing: str | None, account: str | None) -> dict[str, str]:
  """src/lib/salary/payment/bank-account.ts payeeAccountParts: `{"clearing4", "account_digits"}` of a payable pair,
  else a PayeeAccountError naming the payee (never the number). Stub (PLAN 4.10), needed by banking.api.06
  (lib/payments/pain001-supplier.ts)."""
  raise PortStub("src/lib/salary/payment/bank-account.ts:payeeAccountParts")


def lookup_bic_by_clearing(clearing: str | None) -> str | None:
  """src/lib/salary/payment/bank-account.ts lookupBicByClearing: the BIC of a confidently known clearing range, else
  None. Stub (PLAN 4.10), needed by banking.api.06 (lib/payments/batch-service.ts)."""
  raise PortStub("src/lib/salary/payment/bank-account.ts:lookupBicByClearing")


def lookup_bic_by_bank_name(name: str | None) -> str | None:
  """src/lib/salary/payment/bank-account.ts lookupBicByBankName: the BIC of a free-text bank name, else None. Stub
  (PLAN 4.10), needed by banking.api.06 (lib/payments/batch-service.ts)."""
  raise PortStub("src/lib/salary/payment/bank-account.ts:lookupBicByBankName")


async def load_payroll_config(session: Any, year: int) -> dict[str, Any]:
  """src/lib/salary/payroll-config.ts loadPayrollConfig: the year's salary_payroll_config row as the TS PayrollConfig
  object (camelCase keys: configYear, milersattningEgenBil, milersattningFormansbilFossil, milersattningFormansbilEl,
  traktamenteHeldag, ...; numbers as JS numbers). Raises PayrollConfigMissingError (code
  SALARY_PAYROLL_CONFIG_MISSING) when the year has no row, and the database error when the read fails. Stub (PLAN
  4.10), needed by purchasing.api.01 (lib/mileage/mileage-service.ts)."""
  raise PortStub("src/lib/salary/payroll-config.ts:loadPayrollConfig")


def get_line_item_account(item_type: str, employment_type: str = "employee") -> str:
  """src/lib/salary/account-mapping.ts getLineItemAccount: the BAS account of a salary line item type ('mileage_taxfree'
  -> '7331', 'mileage_taxable' -> '7332', 'expense_reimbursement' -> '2820', ...; the company owner's wage accounts
  differ). Stub (PLAN 4.10), needed by purchasing.api.01 (lib/mileage/mileage-service.ts)."""
  raise PortStub("src/lib/salary/account-mapping.ts:getLineItemAccount")


async def find_payslip_line_for_claim(session: Any, company_id: Any, claim_id: str) -> dict[str, Any] | None:
  """src/lib/salary/expense-claim-lines.ts findPayslipLineForClaim: where an expense claim is scheduled on a payslip,
  `{line_id, salary_run_id, run_status, period_year, period_month}` (the salary_line_items row whose
  source_expense_claim_id is the claim, through its salary_run_employees row to the run), or None. Raises
  `Failed to look up the claim's payslip line: <message>` on a failed read. Stub (PLAN 4.10), needed by
  purchasing.api.01 (lib/expenses/expense-claims-service.ts deleteExpenseClaim)."""
  raise PortStub("src/lib/salary/expense-claim-lines.ts:findPayslipLineForClaim")


def validate_personnummer(personnummer: str) -> dict[str, Any]:
  """src/lib/salary/personnummer-format.ts validatePersonnummer: {valid: True} or {valid: False, error: <Swedish
  message>} for a 12-digit personnummer or samordningsnummer (format, year/month/day, Luhn over the last 10 digits).
  Stub (PLAN 4.10) for invoicing.api.01 (build-invoice-write.ts)."""
  raise PortStub("src/lib/salary/personnummer-format.ts:validatePersonnummer")


def expand_personnummer_to12(value: str, now: Any = None) -> str | None:
  """src/lib/salary/personnummer-format.ts expandPersonnummerTo12: 10 or 12 digits to the 12-digit form (century the
  most recent birth date not after `now`, minus 100 with a '+'), else None. Stub (PLAN 4.10) for invoicing.api.01."""
  raise PortStub("src/lib/salary/personnummer-format.ts:expandPersonnummerTo12")


def extract_last4(personnummer: str) -> str:
  """src/lib/salary/personnummer-format.ts extractLast4: the last four digits. Stub (PLAN 4.10) for invoicing.api.01."""
  raise PortStub("src/lib/salary/personnummer-format.ts:extractLast4")
