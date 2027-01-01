"""What Hem reads from the worklist, the notices and the open questions (agent.api.06/13/25). Stubs (PLAN 4.10) for
workspace.web.01/02 (api.workspace.hem); the agent module replaces each with its port.

Every read answers the shape of the TS as plain JSON values (keys as in the TS, a numeric as Decimal). The TS started
them together and shared their promises; one session runs one statement at a time, so a caller passes the answers it
already has. Each list soft-fails to empty (or None) with a logged error, as in the TS.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

type Row = dict[str, Any]

_CATEGORIES = "src/lib/worklist/categories.ts"

# src/lib/worklist/categories.ts SUGGESTED_MATCH_SCAN_CAP (value stub, RULINGS 1).
SUGGESTED_MATCH_SCAN_CAP = 200


async def get_worklist_counts(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  user_id: UUID | None = None,
  suggested_matches: Sequence[Row] | None = None,
  expense_payouts_due: Sequence[Row] | None = None,
  skattekonto_payment_due: Row | None = None,
  missing_underlag: Row | None = None,
  bank_switch_due: Sequence[Row] | None = None,
  payments_verification_due: Row | None = None,
  supplier_payee_changes_due: Sequence[Row] | None = None,
  payments_failed_due: Sequence[Row] | None = None,
  open_suggestions: Sequence[Row] | None = None,
  documents_to_sign: Sequence[Row] | None = None,
  attested_to_pay_due: Row | None = None,
  payments_to_sign_due: Row | None = None,
) -> Row:
  """getWorklistCounts: WorklistCounts, the one source of the pending-work numbers. `user_id` counts the per-person rows
  (documents_to_sign) for that person. The other keywords are the reads Hem
  already made. A None is ambiguous for the four that may answer None: the port has to tell "not read" from "none due",
  or read those again."""
  raise PortStub("src/lib/worklist/aggregate.ts:getWorklistCounts")


async def list_suggested_matches(session: AsyncSession, company_id: UUID | str, limit: int = 20) -> list[Row]:
  """listSuggestedMatches: SuggestedMatch rows, the matches one click confirms."""
  raise PortStub(f"{_CATEGORIES}:listSuggestedMatches")


async def list_expense_payouts_due(session: AsyncSession, company_id: UUID | str) -> list[Row]:
  """listExpensePayoutsDue: ExpensePayoutDue, one per person owed for utlägg."""
  raise PortStub(f"{_CATEGORIES}:listExpensePayoutsDue")


async def list_bank_switch_due(session: AsyncSession, company_id: UUID | str, now: datetime) -> list[Row]:
  """listBankSwitchDue: BankSwitchDue, one per connection still to switch."""
  raise PortStub(f"{_CATEGORIES}:listBankSwitchDue")


async def list_payments_verification_due(session: AsyncSession, company_id: UUID | str, now: datetime) -> Row | None:
  """listPaymentsVerificationDue: PaymentsVerificationDue, or None."""
  raise PortStub(f"{_CATEGORIES}:listPaymentsVerificationDue")


async def list_supplier_invoice_attests_due(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> list[Row]:
  """listSupplierInvoiceAttestsDue: SupplierInvoiceAttestDue, the invoices waiting for this person's attest."""
  raise PortStub(f"{_CATEGORIES}:listSupplierInvoiceAttestsDue")


async def list_documents_to_sign(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, now: datetime) -> list[Row]:
  """listDocumentsToSign: DocumentToSignDue, the documents waiting for this person's BankID signature."""
  raise PortStub(f"{_CATEGORIES}:listDocumentsToSign")


async def list_supplier_payee_changes_due(session: AsyncSession, company_id: UUID | str) -> list[Row]:
  """listSupplierPayeeChangesDue: SupplierPayeeChangeDue, the bank details nobody decided on."""
  raise PortStub(f"{_CATEGORIES}:listSupplierPayeeChangesDue")


async def list_payments_failed_due(session: AsyncSession, company_id: UUID | str) -> list[Row]:
  """listPaymentsFailedDue: PaymentFailedDue, the supplier invoices whose bank payment did not go through."""
  raise PortStub(f"{_CATEGORIES}:listPaymentsFailedDue")


async def list_attested_to_pay_due(session: AsyncSession, company_id: UUID | str, *, payments_failed: Sequence[Row] | None = None) -> Row | None:
  """listAttestedToPayDue: AttestedToPayDue, less the invoices of `payments_failed` (read here when not passed)."""
  raise PortStub(f"{_CATEGORIES}:listAttestedToPayDue")


async def list_payments_to_sign_due(session: AsyncSession, company_id: UUID | str) -> Row | None:
  """listPaymentsToSignDue: PaymentsToSignDue, or None."""
  raise PortStub(f"{_CATEGORIES}:listPaymentsToSignDue")


async def list_missing_underlag_sample(session: AsyncSession, company_id: UUID | str) -> Row:
  """listMissingUnderlagSample: MissingUnderlagSample {total, sampled, top}."""
  raise PortStub("src/lib/worklist/missing-underlag.ts:listMissingUnderlagSample")


async def list_resume_items(session: AsyncSession, company_id: UUID | str, now: datetime) -> list[Row]:
  """listResumeItems: ResumeItem, the drafts of the Fortsätt pane."""
  raise PortStub("src/lib/worklist/resume.ts:listResumeItems")


async def count_open_questions(session: AsyncSession, company_id: UUID | str) -> int:
  """countOpenQuestions: 0 where the question list is not switched on, and on a failed read."""
  raise PortStub("src/lib/questions/app-answer.ts:countOpenQuestions")


async def list_app_questions(session: AsyncSession, company_id: UUID | str) -> list[Row]:
  """listAppQuestions: AppQuestion, the company's open questions with their evidence lines, the oldest first. Raises on a
  failed read."""
  raise PortStub("src/lib/questions/app-answer.ts:listAppQuestions")


async def has_answer_since(session: AsyncSession, company_id: UUID | str, since: datetime) -> bool:
  """hasAnswerSince: False where the question list is not switched on, and on a failed read."""
  raise PortStub("src/lib/questions/app-answer.ts:hasAnswerSince")


async def get_company_notices(session: AsyncSession, company_id: UUID | str, *, user_id: UUID | str, now: datetime) -> list[Row]:
  """getCompanyNotices: the Notice rows in priority order, less what the user dismissed. The reap of stale dismissals
  ran after the response (deferReap); where it runs here is the port's to decide."""
  raise PortStub("src/lib/notices/aggregate.ts:getCompanyNotices")
