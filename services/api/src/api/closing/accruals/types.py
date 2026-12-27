"""The accrual proposals of the year-end wizard (src/lib/bokslut/accruals/types.ts)."""

from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

type AccrualKind = Literal[
  "vacation_liability_change",
  "audit_fee",
  "social_fees_on_accrued_salary",
  "manual_prepaid_expense",
  "manual_accrued_expense",
  "deferred_revenue",
  "accrued_interest",
  "accrued_utility",
]


class AccrualLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str


class AccrualProposal(TypedDict):
  """A single accrual proposal the wizard renders as one card."""

  kind: AccrualKind
  # Short Swedish label for UI cards.
  label: str
  # One-sentence Swedish explanation.
  description: str
  # SEK amount displayed in the card header. Always positive.
  amount: Decimal
  # Final voucher lines if the user accepts. Already balanced.
  lines: list[AccrualLine]
  # The date the entry should be reversed on (typically Jan 1 of the next year), or None for an accrual that
  # intentionally does not reverse (semesterlöneskuld carries forward, see assess_vacation_liability).
  reverses_on: str | None
  # Soft warnings the UI surfaces beside the card. Never blockers.
  warnings: list[str]
  # Calculator-specific breakdown for the "Visa beräkning" panel.
  computation: NotRequired[dict[str, Any]]


class VacationProposalEmployee(TypedDict):
  """One employee in the semesterlöneskuld proposal's `computation.employees`:
  liability = valued_days x day_value + earning_pay + variable_pay."""

  employee_id: str
  employee_name: str
  employment_start: str
  vacation_rule: str
  entitled_days: Decimal
  valued_days: Decimal
  day_value: Decimal
  day_value_estimated: bool
  earning_pay: Decimal
  variable_pay: Decimal
  liability: Decimal


class AccrualsFiscalPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str


class AccrualsProposal(TypedDict):
  """Snapshot of accrual proposals for a fiscal period."""

  fiscalPeriod: AccrualsFiscalPeriod
  proposals: list[AccrualProposal]
  # Reasons a detector looked and declined to propose (Swedish, one per detector). The UI shows them where the card
  # would have been, so a missing proposal never reads as "nothing to do".
  notices: list[str]
