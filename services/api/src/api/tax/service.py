"""Tax services. Stubs for the parts other modules need before tax is ported (PLAN 4.10)."""

from collections.abc import Set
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
