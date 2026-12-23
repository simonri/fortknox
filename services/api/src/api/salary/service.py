"""Salary services other modules import: the ported functions re-exported from their submodules, and stubs for the
parts not ported yet (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub
from api.salary.account_mapping import get_line_item_account
from api.salary.agi.xml_generator import generate_agi_xml
from api.salary.calculation_policy import SalaryCalculationPolicySchema
from api.salary.expense_claim_lines import find_payslip_line_for_claim
from api.salary.jamkning_rules import JamkningIssue, validate_jamkning
from api.salary.ku10_generator import generate_ku10_xml
from api.salary.mark_paid import mark_salary_run_paid
from api.salary.medelantal import compute_medelantal_anstallda, has_medelantal_override, resolve_medelantal_anstallda
from api.salary.payment.bank_account import (
  SVEA_BANK_BICS,
  BankIssue,
  is_svea_bank_iban,
  lookup_bic_by_bank_name,
  lookup_bic_by_clearing,
  normalize_bank_number,
  payee_account_parts,
  resolve_domestic_bank_account,
  settings_bank_bic,
  validate_employee_bank_account,
)
from api.salary.payment.payment_file_archive import list_salary_payment_files
from api.salary.payroll_config import load_payroll_config
from api.salary.payslips.email_template import PayslipLinkEmail, build_payslip_link_email
from api.salary.personnummer import (
  decrypt_personnummer,
  encrypt_personnummer,
  expand_personnummer_to_12,
  extract_last4,
  mask_personnummer,
  validate_personnummer,
)

expand_personnummer_to12 = expand_personnummer_to_12

__all__ = [
  "SVEA_BANK_BICS",
  "BankIssue",
  "JamkningIssue",
  "PayslipLinkEmail",
  "SalaryCalculationPolicySchema",
  "build_payslip_link_email",
  "compute_medelantal_anstallda",
  "decrypt_personnummer",
  "encrypt_personnummer",
  "expand_personnummer_to12",
  "extract_last4",
  "find_payslip_line_for_claim",
  "generate_agi_xml",
  "generate_ku10_xml",
  "get_line_item_account",
  "has_medelantal_override",
  "is_svea_bank_iban",
  "list_salary_payment_files",
  "load_payroll_config",
  "lookup_bic_by_bank_name",
  "lookup_bic_by_clearing",
  "mark_salary_run_paid",
  "mask_personnummer",
  "normalize_bank_number",
  "payee_account_parts",
  "resolve_domestic_bank_account",
  "settings_bank_bic",
  "resolve_medelantal_anstallda",
  "validate_employee_bank_account",
  "validate_jamkning",
  "validate_personnummer",
]


def build_fora_file(input_: Any) -> Any:
  """src/lib/salary/fora/file.ts buildForaFile: the Fora premium report file, {ok: false, issues} when the
  organisationsnummer has no key (FORA_ORG_NUMBER_MISSING). Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/salary/fora/file.ts:buildForaFile")
