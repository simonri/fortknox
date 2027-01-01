"""Per-category worklist queries, the single owner of every pending-work predicate (port of src/lib/worklist/categories.ts).

Ported: how a count that could not be read is logged and noticed. The queries themselves are stubs (PLAN 4.10) until agent.api.13
part 3 ports them. A count answers 0 through `log_and_zero` when its read fails, never an error: a broken badge must not take down
the page. The counts of one answer share one session, so each runs its read in a savepoint.
"""

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.logger import create_logger
from api.common.port_stub import PortStub

log = create_logger("worklist")

_SOURCE: Final = "src/lib/worklist/categories.ts"

# A missing column or table: the minutes between a deploy and its migration.
_SCHEMA_GAP_CODES: Final = frozenset({"42703", "42P01"})

# The categories whose read failed while the caller watches, or None when nobody does.
_failed_counts: ContextVar[list[str] | None] = ContextVar("worklist_failed_counts", default=None)

# The open inbox items, of the given ones, that ride on another one (api.agent.worklist.inbox_companions).
type CompanionIds = Callable[[Sequence[Mapping[str, Any]]], Awaitable[AbstractSet[str]]]


def log_and_zero(category: str, company_id: UUID | str, error: BaseException) -> int:
  """logAndZero: 0 for a count that could not be read, with what failed in the log. A schema gap clears itself, so it is a warning and
  not reported as a failed count: that count is correctly zero until the schema exists."""
  described = database_error_fields(error) or {"message": str(error), "code": None}
  code = described["code"]
  fields = {"companyId": str(company_id), "reason": described["message"], "code": code}
  if code in _SCHEMA_GAP_CODES:
    log.warn(f"worklist count skipped, schema not migrated yet: {category}", fields)
    return 0
  log.error(f"worklist count failed: {category}", fields)
  failed = _failed_counts.get()
  if failed is not None and category not in failed:
    failed.append(category)
  return 0


@contextmanager
def watch_count_failures() -> Iterator[list[str]]:
  """watchCountFailures: the categories whose read failed inside the block, so a caller that says "Allt är klart" on a zero total can
  say instead that not everything could be read."""
  failed: list[str] = []
  token = _failed_counts.set(failed)
  try:
    yield failed
  finally:
    _failed_counts.reset(token)


@dataclass(frozen=True, slots=True)
class CollectionWork:
  decision: int
  batch_ready: int


async def count_collection_decisions_and_batch(session: AsyncSession, company_id: UUID | str) -> CollectionWork:
  raise PortStub(f"{_SOURCE}:countCollectionDecisionsAndBatch")


async def get_overdue_invoices_due(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> dict[str, Any] | None:
  """OverdueInvoicesDue {count, remaining_sek, unconverted_count, oldest_due_date, oldest_days_overdue}, None when none is overdue."""
  raise PortStub(f"{_SOURCE}:getOverdueInvoicesDue")


async def count_inbox_documents(session: AsyncSession, company_id: UUID | str, *, companion_ids: CompanionIds | None = None) -> int:
  """The documents of the open inbox items, each once, without the items `companion_ids` names."""
  raise PortStub(f"{_SOURCE}:countInboxDocuments")


async def count_verifikat_missing_document(session: AsyncSession, company_id: UUID | str) -> int:
  """The posted verifikat without underlag (verifikat_without_documents' total_count with p_limit 1)."""
  raise PortStub(f"{_SOURCE}:countVerifikatMissingDocument")


async def count_reconciliation_due(session: AsyncSession, company_id: UUID | str, now: Any = None) -> int:
  raise PortStub(f"{_SOURCE}:countReconciliationDue")


async def count_documents_to_sign(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countDocumentsToSign")


async def count_unbooked_transactions(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countUnbookedTransactions")


async def count_open_bank_rows(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countOpenBankRows")


async def count_found_pairs(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countFoundPairs")


async def count_unbooked_skattekonto_rows(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countUnbookedSkattekontoRows")


async def count_suggested_matches(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countSuggestedMatches")


async def count_supplier_invoices_awaiting_approval(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countSupplierInvoicesAwaitingApproval")


async def count_held_documents(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countHeldDocuments")


async def count_unclassified_documents(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countUnclassifiedDocuments")


async def count_document_field_reviews(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countDocumentFieldReviews")


async def count_arkiv_findings(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countArkivFindings")


async def count_missed_agreement_payments(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countMissedAgreementPayments")


async def count_failed_peppol_deliveries(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countFailedPeppolDeliveries")


async def count_collection_attention(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countCollectionAttention")


async def count_collection_settlements_to_book(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countCollectionSettlementsToBook")


async def count_collected_payments_to_book(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countCollectedPaymentsToBook")


async def count_deadlines_needing_action(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countDeadlinesNeedingAction")


async def count_pending_operations(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countPendingOperations")


async def count_reminder_batch_ready(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countReminderBatchReady")


async def count_expense_payouts_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countExpensePayoutsDue")


async def count_bank_switch_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countBankSwitchDue")


async def count_supplier_payee_changes_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countSupplierPayeeChangesDue")


async def count_payments_failed_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countPaymentsFailedDue")


async def count_payments_to_sign_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countPaymentsToSignDue")


async def count_payments_verification_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countPaymentsVerificationDue")


async def count_skattekonto_payment_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countSkattekontoPaymentDue")


async def count_attested_to_pay_due(session: AsyncSession, company_id: UUID | str) -> int:
  raise PortStub(f"{_SOURCE}:countAttestedToPayDue")
