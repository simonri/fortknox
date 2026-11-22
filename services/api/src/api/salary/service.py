"""Salary services other modules import: the ported functions re-exported from their submodules, and stubs for the
parts not ported yet (PLAN 4.10)."""

from api.salary.agi.xml_generator import generate_agi_xml
from api.salary.calculation_policy import SalaryCalculationPolicySchema
from api.salary.jamkning_rules import JamkningIssue, validate_jamkning
from api.salary.ku10_generator import generate_ku10_xml
from api.salary.mark_paid import mark_salary_run_paid
from api.salary.medelantal import compute_medelantal_anstallda, has_medelantal_override, resolve_medelantal_anstallda
from api.salary.payment.bank_account import (
  BankIssue,
  lookup_bic_by_bank_name,
  lookup_bic_by_clearing,
  normalize_bank_number,
  payee_account_parts,
  resolve_domestic_bank_account,
  validate_employee_bank_account,
)
from api.salary.payment.payment_file_archive import list_salary_payment_files
from api.salary.payslips.email_template import PayslipLinkEmail, build_payslip_link_email
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer

__all__ = [
  "BankIssue",
  "JamkningIssue",
  "PayslipLinkEmail",
  "SalaryCalculationPolicySchema",
  "build_payslip_link_email",
  "compute_medelantal_anstallda",
  "decrypt_personnummer",
  "encrypt_personnummer",
  "generate_agi_xml",
  "generate_ku10_xml",
  "has_medelantal_override",
  "list_salary_payment_files",
  "lookup_bic_by_bank_name",
  "lookup_bic_by_clearing",
  "mark_salary_run_paid",
  "normalize_bank_number",
  "payee_account_parts",
  "resolve_domestic_bank_account",
  "resolve_medelantal_anstallda",
  "validate_employee_bank_account",
  "validate_jamkning",
]
