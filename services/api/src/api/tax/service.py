"""Tax services. Stubs for the parts other modules need before tax is ported (PLAN 4.10)."""

from collections.abc import Mapping, Set
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


def suggest_category(description: str) -> str | None:
  """src/lib/tax/expense-warnings.ts suggestCategory: the transaction category a description's keywords point at (the
  first of its case-insensitive patterns that matches: software, equipment, travel, marketing, professional services,
  education, office, bank fees, card fees, currency exchange), else None. Stub (PLAN 4.10) for banking.api.02
  (category-suggestions.ts getSuggestedCategories)."""
  raise PortStub("src/lib/tax/expense-warnings.ts:suggestCategory")


def is_swedish_holiday_iso(iso_date: str) -> bool:
  """src/lib/tax/swedish-holidays.ts isSwedishHolidayISO: whether a YYYY-MM-DD date is a Swedish public holiday
  (helgdag). Read off the string alone, so callers on UTC boundaries (computePremiumLines) get a stable answer."""
  from api.tax.swedish_holidays import get_swedish_holidays

  year = iso_date[:4]
  return year.isascii() and year.isdigit() and int(year) > 0 and iso_date in get_swedish_holidays(int(year))


def build_info_sru(submitter: Any, now: Any) -> str:
  raise PortStub("src/lib/reports/sru/envelope.ts:buildInfoSru")


def generate_sru_submission(declaration: Any) -> Any:
  """src/lib/reports/ink2/sru-generator.ts generateSRUSubmission: the INK2 INFO.SRU and BLANKETTER.SRU files
  ({infoSru, blanketterSru}), the redovisare identity through to_redovisare12. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/reports/ink2/sru-generator.ts:generateSRUSubmission")


def generate_ne_sru_submission(declaration: Any) -> Any:
  """src/lib/reports/ne-bilaga/sru-generator.ts generateNESRUSubmission: the NE-bilaga SRU files, the owner's
  personnummer through to_redovisare12. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/reports/ne-bilaga/sru-generator.ts:generateNESRUSubmission")


class _SruBlockedError(Exception):
  def __init__(self, blockers: list[str]) -> None:
    super().__init__(" ".join(blockers))
    self.blockers = blockers


class Ink2SruBlockedError(_SruBlockedError):
  """src/lib/reports/ink2/sru-generator.ts Ink2SruBlockedError: the declaration does not tie to the books, for `blockers`'
  reasons, so generate_sru_submission refuses it. Ported ahead by reports.api.01 (the ink2 route answers it by its code)."""


class NESruBlockedError(_SruBlockedError):
  """src/lib/reports/ne-bilaga/sru-generator.ts NESruBlockedError, the same rule for the NE-bilaga. Ported ahead by
  reports.api.01."""


def ink2_zip_filename(declaration: Mapping[str, Any]) -> str:
  """src/lib/reports/ink2/sru-generator.ts getZipFilename: INK2_SRU_<org number>_<year>.zip. Stub (PLAN 4.10) for reports.api.01."""
  raise PortStub("src/lib/reports/ink2/sru-generator.ts:getZipFilename")


def ne_zip_filename(declaration: Mapping[str, Any]) -> str:
  """src/lib/reports/ne-bilaga/sru-generator.ts getZipFilename: NE_SRU_<org number>_<year>.zip. Stub (PLAN 4.10) for
  reports.api.01."""
  raise PortStub("src/lib/reports/ne-bilaga/sru-generator.ts:getZipFilename")


async def generate_ne_declaration(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """src/lib/reports/ne-bilaga/ne-engine.ts generateNEDeclaration: the NE-bilaga, its `rutor` keyed R1 to R11. Stub (PLAN 4.10)
  for reports.api.01 (GET /reports/ne-bilaga and the statement reconciliation)."""
  raise PortStub("src/lib/reports/ne-bilaga/ne-engine.ts:generateNEDeclaration")


# src/lib/tax/ku-signal.ts OWNER_LOAN_ACCOUNTS and DIVIDEND_ACCOUNT (owner-value stubs, RULINGS 1; pinned by
# tests/tenancy/test_owner_value_stubs.py): lån från närstående personer, and outtagen vinstutdelning.
OWNER_LOAN_ACCOUNTS: tuple[str, ...] = ("2393", "2893")
DIVIDEND_ACCOUNT = "2898"


def is_owner_loan_interest_account(account_number: str) -> bool:
  """src/lib/tax/ku-signal.ts isOwnerLoanInterestAccount: räntekostnader 8400-8429 without 8422 and 8423. Stub (PLAN
  4.10) for tenancy.delta.02 (GET /settings/ku-signal)."""
  raise PortStub("src/lib/tax/ku-signal.ts:isOwnerLoanInterestAccount")


def ku_signal_triggers(lines: list[dict[str, Any]], excluded_entry_ids: Set[str] = frozenset()) -> list[dict[str, Any]]:
  """src/lib/tax/ku-signal.ts kuSignalTriggers: what in these posted, non-storno lines owes kontrolluppgifter
  (interest on an ägarlån per year from the 100 kr floor, most recent year first; utdelning), the verifikat in
  `excluded_entry_ids` (the bokslutsverifikat) left out. Line debit_amount/credit_amount and the trigger amounts are
  Decimal (numeric money columns, RULINGS 2). Stub (PLAN 4.10) for tenancy.delta.02."""
  raise PortStub("src/lib/tax/ku-signal.ts:kuSignalTriggers")


async def skattekonto_shape_accounts(session: AsyncSession, company_id: UUID) -> list[str]:
  """The `skattekonto_shape_accounts(p_company_id)` RPC (db_objects: tax, python_service): the accounts the VAT functions
  treat as the skattekonto when they recognise a pure 26xx movement against it: 1630, plus 2012 for an enskild firma.
  Stub (PLAN 4.10) for bookkeeping.tests.07 (tests/pg/voucher-vat-impact-shapes)."""
  raise PortStub("function:skattekonto_shape_accounts")


AGI_RECEIPT_STATUSES: tuple[str, ...] = ("submitted", "accepted")
"""src/lib/deadlines/agi-filed.ts AGI_RECEIPT_STATUSES: the agi_declarations statuses that carry Skatteverket's filing receipt.
Owner-value stub (RULINGS 2026-11-15 ruling 1) for banking.api.15, pinned by tests/banking/test_payments_order_prepare_skattekonto.py."""


def get_agi_payment_due_date(year: int, month: int, settings: Mapping[str, Any]) -> str | None:
  """src/lib/tax/deadline-config.ts getAgiPaymentDueDate over {vat_registered, vat_taxable_base_over_40m}: the day (YYYY-MM-DD) one AGI
  period's tax and employer contributions must be on the skattekonto (the 12th, 17th in January and August; the 12th, 17th in January,
  above the SEK 40M base), moved to the first banking day on or after it. Stub (PLAN 4.10) for banking.api.15."""
  raise PortStub("src/lib/tax/deadline-config.ts:getAgiPaymentDueDate")


async def read_agi_payment_period_conflict(session: AsyncSession, company_id: UUID | str, declaration: Mapping[str, Any]) -> dict[str, Any] | None:
  """src/lib/deadlines/agi-payable-declaration.ts readAgiPaymentPeriodConflict over {salary_run_id, status, period_year, period_month}:
  the refusal to pay a declaration that holds one run's totals while another live run is paid out in its month (crm#1768), {code:
  "AGI_PAYMENT_PERIOD_CONFLICT", details, messageSv, messageEn}, or None when it may be paid. Raises where the TS answered ok false (a
  failed read): the caller refuses rather than pays. Stub (PLAN 4.10) for banking.api.15."""
  raise PortStub("src/lib/deadlines/agi-payable-declaration.ts:readAgiPaymentPeriodConflict")
