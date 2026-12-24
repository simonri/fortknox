"""Tax services. Stubs for the parts other modules need before tax is ported (PLAN 4.10)."""

from collections.abc import Mapping, Set
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.tax.deadline_config import get_agi_payment_due_date as get_agi_payment_due_date
from api.tax.swedish_holidays import is_swedish_holiday_iso as is_swedish_holiday_iso


def suggest_category(description: str) -> str | None:
  """src/lib/tax/expense-warnings.ts suggestCategory: the transaction category a description's keywords point at (the
  first of its case-insensitive patterns that matches: software, equipment, travel, marketing, professional services,
  education, office, bank fees, card fees, currency exchange), else None. Stub (PLAN 4.10) for banking.api.02
  (category-suggestions.ts getSuggestedCategories)."""
  raise PortStub("src/lib/tax/expense-warnings.ts:suggestCategory")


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


async def read_agi_payment_period_conflict(session: AsyncSession, company_id: UUID | str, declaration: Mapping[str, Any]) -> dict[str, Any] | None:
  """src/lib/deadlines/agi-payable-declaration.ts readAgiPaymentPeriodConflict over {salary_run_id, status, period_year, period_month}:
  the refusal to pay a declaration that holds one run's totals while another live run is paid out in its month (crm#1768), {code:
  "AGI_PAYMENT_PERIOD_CONFLICT", details, messageSv, messageEn}, or None when it may be paid. Raises where the TS answered ok false (a
  failed read): the caller refuses rather than pays. Stub (PLAN 4.10) for banking.api.15."""
  raise PortStub("src/lib/deadlines/agi-payable-declaration.ts:readAgiPaymentPeriodConflict")
