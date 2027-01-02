"""Per-category worklist counts, the single owner of every pending-work predicate (port of src/lib/worklist/categories.ts, with the lists
in api.agent.worklist.due and api.agent.worklist.suggested_matches).

A count answers 0 through `log_and_zero` when its read fails, never an error: a broken badge must not take down the page. The counts of
one answer share one session, so each runs its read in a savepoint (api.agent.worklist.failed_reads).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.daily_batches import DAILY_BATCH_TYPES
from api.agent.worklist.due import get_overdue_invoices_due as get_overdue_invoices_due
from api.agent.worklist.due import (
  list_attested_to_pay_due,
  list_bank_switch_due,
  list_documents_to_sign,
  list_expense_payouts_due,
  list_payments_failed_due,
  list_payments_to_sign_due,
  list_payments_verification_due,
  list_skattekonto_payment_due,
  list_supplier_payee_changes_due,
)
from api.agent.worklist.failed_reads import count_rows, error_reason, log, log_and_zero, read_or, read_rows
from api.agent.worklist.failed_reads import watch_count_failures as watch_count_failures
from api.agent.worklist.suggested_matches import SUGGESTED_MATCH_SCAN_CAP, list_suggested_matches
from api.agent.worklist_collections import collection_attention_case_ids
from api.bookkeeping.verifikat_without_documents import verifikat_without_documents
from api.cash_accounts.twins import superseded_twins
from api.common.dates import previous_month_end_iso, today_iso_stockholm
from api.deadlines.open import OPEN_DEADLINES_SQL
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, WHERE_INBOX_ITEM_OPEN, is_open_inbox_item, with_document_hold
from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE, collection_work_counts
from api.invoices.collections_settlements_view import PAYMENT_STATUSES_TO_BOOK, SETTLEMENT_STATUSES_TO_BOOK
from api.invoices.peppol_failed_invoices import list_peppol_failed_invoice_ids
from api.invoices.reminders_pending_batch import read_pending_reminder_batch
from api.skatteverket.skattekonto_open_rows import SKATTEKONTO_ROW_OPEN, read_skattekonto_opening_date
from api.supplier_invoices.attest_policy_read import load_accounting_method, load_attest_policy_on
from api.supplier_invoices.lifecycle import ATTESTABLE_SUPPLIER_INVOICE_STATUSES, company_attests_supplier_invoices

# More open inbox items than this is pathological: the count stops there instead of reading them all on every badge.
_INBOX_SCAN_CAP: Final = 1000

REVIEW_RECENT_DAYS: Final = 60

_COMPANY: Final = "company_id = CAST(:c AS uuid)"

# The open inbox items, of the given ones, that ride on another one (api.agent.worklist.inbox_companions).
type CompanionIds = Callable[[Sequence[Mapping[str, Any]]], Awaitable[AbstractSet[str]]]


def _uuid(value: UUID | str) -> UUID:
  return value if isinstance(value, UUID) else UUID(value)


# The bank and the skattekonto --------------------------------------------------------------------------------------------------------


async def count_unbooked_transactions(session: AsyncSession, company_id: UUID | str) -> int:
  """countUnbookedTransactions: the bank rows that wait for a triage decision. Every booking flow sets is_business, so NULL is enough."""
  return await count_rows(session, "book_transaction", company_id, f"transactions WHERE {_COMPANY} AND is_business IS NULL AND NOT is_ignored")


async def count_open_bank_rows(session: AsyncSession, company_id: UUID | str) -> int:
  """countOpenBankRows: Att bokföra's bank rows, those triaged as business that never got a verifikat included."""
  return await count_rows(session, "book_transaction", company_id, f"open_bank_rows WHERE {_COMPANY}")


async def count_found_pairs(session: AsyncSession, company_id: UUID | str) -> int:
  """countFoundPairs: the open bank rows without underlag that an open inbox item looks paid by. Att bokföra shows the document on the bank
  row (Kvitto hittat), so it is subtracted from the documents."""
  return await count_rows(
    session,
    "inbox_document",
    company_id,
    f"""open_bank_rows WHERE {_COMPANY} AND document_id IS NULL AND id IN (
          SELECT bank_match_transaction_id FROM invoice_inbox_items
           WHERE {_COMPANY} AND document_id IS NOT NULL AND bank_match_transaction_id IS NOT NULL {WHERE_INBOX_ITEM_OPEN} LIMIT :cap)""",
    cap=_INBOX_SCAN_CAP,
  )


async def count_unbooked_skattekonto_rows(session: AsyncSession, company_id: UUID | str) -> int:
  """countUnbookedSkattekontoRows: the open skattekonto rows, without those the ingående balans carries. The IB is read only when there is a
  row to date, and every open row counts when it cannot be read: work is never hidden on a failed read."""

  async def count_open(opening_date: str | None) -> int:
    source = f"skattekonto_transactions WHERE {_COMPANY} AND {SKATTEKONTO_ROW_OPEN}"
    return await count_rows(session, "book_skattekonto", company_id, source, opening_date=opening_date)

  undated = await count_open(None)
  if undated == 0:
    return 0
  try:
    async with session.begin_nested():
      opening_date = await read_skattekonto_opening_date(session, company_id)
  except Exception as error:
    log.warn("book_skattekonto: opening balance read failed; counting every open row", {"companyId": str(company_id), "error": error_reason(error)["reason"]})
    return undated
  return await count_open(opening_date) if opening_date else undated


async def count_skattekonto_payment_due(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> int:
  return int(await list_skattekonto_payment_due(session, company_id, today) is not None)


async def count_suggested_matches(session: AsyncSession, company_id: UUID | str) -> int:
  """countSuggestedMatches: the length of the list, so the badge never claims a match the list does not show."""
  return len(await list_suggested_matches(session, company_id, SUGGESTED_MATCH_SCAN_CAP))


async def count_bank_switch_due(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> int:
  return len(await list_bank_switch_due(session, company_id, now))


async def count_reconciliation_due(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> int:
  """countReconciliationDue: the accounts not signed off through the end of the previous month, 0 for a company that never signed anything
  off. The accounts are the reconciliation's: enabled cash accounts, a reconnected one once, and the skattekonto when it has rows."""
  through = previous_month_end_iso(today_iso_stockholm(now))

  async def read() -> int:
    signoffs = await read_rows(
      session,
      f"SELECT account_key, through_date, reopened_at FROM account_reconciliations WHERE {_COMPANY} ORDER BY through_date DESC LIMIT 500",
      c=str(company_id),
    )
    if not signoffs:
      return 0
    covered = {row["account_key"] for row in signoffs if row["reopened_at"] is None and row["through_date"] >= through}
    cash = await read_rows(
      session,
      f"SELECT id, iban, currency, ledger_account, is_primary, created_at FROM cash_accounts WHERE {_COMPANY} AND enabled",
      c=str(company_id),
    )
    twins = await superseded_twins(session, company_id, cash)
    keys = {f"bank:{account['id']}" for account in cash if account["id"] not in twins}
    if await read_rows(session, f"SELECT id FROM skattekonto_transactions WHERE {_COMPANY} LIMIT 1", c=str(company_id)):
      keys.add("skattekonto")
    return len(keys - covered)

  return await read_or(session, "reconciliation_due", company_id, 0, read)


# Documents ----------------------------------------------------------------------------------------------------------------------------


async def count_inbox_documents(session: AsyncSession, company_id: UUID | str, *, companion_ids: CompanionIds | None = None) -> int:
  """countInboxDocuments: the documents of the open inbox items, each once, without the items `companion_ids` names. A pairing that cannot
  be read counts every item."""

  async def read() -> list[dict[str, Any]]:
    return await read_rows(
      session,
      f"""SELECT id, status, source, document_id, resend_email_id, channel_context, kind_hint, extracted_data, routed_to_arkiv_at,
                 matched_transaction_id, created_supplier_invoice_id, created_journal_entry_id, {INBOX_ITEM_DOCUMENT_HOLD}
            FROM invoice_inbox_items WHERE {_COMPANY} AND document_id IS NOT NULL {WHERE_INBOX_ITEM_OPEN} LIMIT :cap""",
      c=str(company_id),
      cap=_INBOX_SCAN_CAP,
    )

  rows = [row for row in map(with_document_hold, await read_or(session, "inbox_document", company_id, [], read)) if is_open_inbox_item(row)]
  companions: AbstractSet[str] = frozenset()
  if companion_ids:
    try:
      async with session.begin_nested():
        companions = await companion_ids(rows)
    except Exception as error:
      log.warn("inbox_document pairing read failed; counting every item", {"companyId": str(company_id), "error": error_reason(error)["reason"]})
  return len({row["document_id"] for row in rows if row["id"] not in companions})


async def count_verifikat_missing_document(session: AsyncSession, company_id: UUID | str) -> int:
  """countVerifikatMissingDocument: the posted verifikat without underlag, the total_count every other surface shows."""

  async def read() -> int:
    page = await verifikat_without_documents(session, company_id, limit=1, offset=0)
    if not page["ok"]:
      raise RuntimeError(page["code"])
    return page["total_count"]

  return await read_or(session, "verifikat_missing_document", company_id, 0, read)


async def count_held_documents(session: AsyncSession, company_id: UUID | str) -> int:
  """countHeldDocuments: documents held at the door, waiting for "rör det här bolaget?"."""
  return await count_rows(session, "document_relevance", company_id, f"document_attachments WHERE {_COMPANY} AND admission_state = 'held'")


def review_since(now: datetime | None = None) -> str:
  """reviewSince: how far back "say what this is" reaches. The read backfill types years of history, and asking about every old document it
  could not name would bury Att göra."""
  return ((now or datetime.now(UTC)) - timedelta(days=REVIEW_RECENT_DAYS)).isoformat()


async def count_unclassified_documents(session: AsyncSession, company_id: UUID | str) -> int:
  """countUnclassifiedDocuments: the recent documents the model could not name, or named with doubt. A booked one is never asked about: the
  verifikat says what it is."""
  return await count_rows(
    session,
    "document_unclassified",
    company_id,
    """document_classifications dc JOIN document_attachments d ON d.id = dc.document_id
        WHERE dc.company_id = CAST(:c AS uuid) AND dc.is_current AND dc.decided_by = 'model' AND dc.relevance = 'relevant'
          AND (dc.doc_type = 'other' OR dc.confidence < 0.6) AND d.created_at >= :since
          AND d.journal_entry_id IS NULL AND d.journal_entry_line_id IS NULL""",
    since=datetime.fromisoformat(review_since()),
  )


async def count_document_field_reviews(session: AsyncSession, company_id: UUID | str) -> int:
  """countDocumentFieldReviews: the extractions with fields a person must settle."""
  return await count_rows(session, "document_field_review", company_id, f"document_extractions WHERE {_COMPANY} AND is_current AND review_fields <> '{{}}'")


async def count_arkiv_findings(session: AsyncSession, company_id: UUID | str) -> int:
  """countArkivFindings: the open findings of the nightly lint."""
  return await count_rows(session, "arkiv_finding", company_id, f"arkiv_findings WHERE {_COMPANY} AND status = 'open'")


async def count_missed_agreement_payments(session: AsyncSession, company_id: UUID | str) -> int:
  """countMissedAgreementPayments: the expected payments of agreements that never came."""
  return await count_rows(session, "agreement_payment_missed", company_id, f"agreement_obligations WHERE {_COMPANY} AND status = 'missed'")


async def count_documents_to_sign(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, now: datetime | None = None) -> int:
  return len(await list_documents_to_sign(session, company_id, user_id, now))


# Supplier invoices and payments -------------------------------------------------------------------------------------------------------


async def count_supplier_invoices_awaiting_approval(session: AsyncSession, company_id: UUID | str) -> int:
  """countSupplierInvoicesAwaitingApproval: the invoices the pages offer Attestera on, 0 for a company without an attest step. The cron
  moves an attested invoice to 'overdue' too: approved_at, not the status, says the attest is done."""

  async def read() -> int:
    if not company_attests_supplier_invoices(await load_accounting_method(session, company_id), await load_attest_policy_on(session, company_id)):
      return 0
    [row] = await read_rows(
      session,
      f"SELECT count(*) FROM supplier_invoices WHERE {_COMPANY} AND status = ANY(:statuses) AND approved_at IS NULL AND NOT is_credit_note",
      c=str(company_id),
      statuses=list(ATTESTABLE_SUPPLIER_INVOICE_STATUSES),
    )
    return row["count"]

  return await read_or(session, "supplier_invoice_approval", company_id, 0, read)


async def count_attested_to_pay_due(session: AsyncSession, company_id: UUID | str) -> int:
  due = await list_attested_to_pay_due(session, company_id)
  return due["count"] if due else 0


async def count_supplier_payee_changes_due(session: AsyncSession, company_id: UUID | str) -> int:
  return len(await list_supplier_payee_changes_due(session, company_id))


async def count_payments_failed_due(session: AsyncSession, company_id: UUID | str) -> int:
  return len(await list_payments_failed_due(session, company_id))


async def count_payments_to_sign_due(session: AsyncSession, company_id: UUID | str) -> int:
  due = await list_payments_to_sign_due(session, company_id)
  return due["count"] if due else 0


async def count_payments_verification_due(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> int:
  return int(await list_payments_verification_due(session, company_id, now) is not None)


async def count_expense_payouts_due(session: AsyncSession, company_id: UUID | str) -> int:
  return len(await list_expense_payouts_due(session, company_id))


# Customer invoices --------------------------------------------------------------------------------------------------------------------


async def count_failed_peppol_deliveries(session: AsyncSession, company_id: UUID | str) -> int:
  """countFailedPeppolDeliveries: the invoices whose latest Peppol delivery failed, the list the invoice chips show."""

  async def read() -> int:
    return len(await list_peppol_failed_invoice_ids(session, company_id))

  return await read_or(session, "peppol_delivery_failed", company_id, 0, read)


async def count_collection_attention(session: AsyncSession, company_id: UUID | str) -> int:
  """countCollectionAttention: the collections cases a person must look at, a row for each reason."""

  async def read() -> int:
    return len(await collection_attention_case_ids(session, company_id))

  return await read_or(session, "collection_attention", company_id, 0, read)


async def count_collection_settlements_to_book(session: AsyncSession, company_id: UUID | str) -> int:
  """countCollectionSettlementsToBook: the provider's payouts to book or answer, as Avräkningar counts them."""
  source = f"collection_settlements WHERE {_COMPANY} AND status = ANY(:statuses)"
  return await count_rows(session, "collection_settlements_to_book", company_id, source, statuses=list(SETTLEMENT_STATUSES_TO_BOOK))


async def count_collected_payments_to_book(session: AsyncSession, company_id: UUID | str) -> int:
  """countCollectedPaymentsToBook: the payments the provider collected that are not booked, as Avräkningar counts them."""
  source = f"collection_collected_payments WHERE {_COMPANY} AND status = ANY(:statuses)"
  return await count_rows(session, "collected_payments_to_book", company_id, source, statuses=list(PAYMENT_STATUSES_TO_BOOK))


@dataclass(frozen=True, slots=True)
class CollectionWork:
  decision: int
  batch_ready: int


async def count_collection_decisions_and_batch(session: AsyncSession, company_id: UUID | str) -> CollectionWork:
  """countCollectionDecisionsAndBatch: the cases waiting for the company's decision outside the pending daily batch, and the items of that
  batch less those an administrator took out. Each read fails on its own; without the removals the batch cannot be counted, so it shows no
  row and its decisions stay on theirs."""

  async def read_cases() -> list[dict[str, Any]]:
    return await read_rows(session, f"SELECT id FROM collection_cases WHERE {_COMPANY} AND is_open AND stage = 'awaiting_decision'", c=str(company_id))

  async def read_batch() -> list[dict[str, Any]]:
    return await read_rows(
      session,
      f"SELECT id, params FROM pending_operations WHERE {_COMPANY} AND operation_type = :type AND status = 'pending' LIMIT 1",
      c=str(company_id),
      type=COLLECTIONS_BATCH_TYPE,
    )

  async def read_removals() -> list[dict[str, Any]]:
    return await read_rows(
      session,
      f"SELECT invoice_id, kind FROM collection_batch_removals WHERE {_COMPANY} AND pending_operation_id = CAST(:batch AS uuid)",
      c=str(company_id),
      batch=batches[0]["id"],
    )

  decisions = [row["id"] for row in await read_or(session, "collection_decision", company_id, [], read_cases)]
  batches = await read_or(session, "collection_batch_ready", company_id, [], read_batch)
  staged = batches[0]["params"].get("items") if batches else None
  items = [item for item in staged if isinstance(item, dict)] if isinstance(staged, list) else []
  if not items:
    return CollectionWork(len(decisions), 0)
  removals = await read_or(session, "collection_batch_ready", company_id, None, read_removals)
  if removals is None:
    return CollectionWork(len(decisions), 0)
  counts = collection_work_counts(decisions, items, removals)
  return CollectionWork(counts["decision"], counts["batchReady"])


async def count_reminder_batch_ready(session: AsyncSession, company_id: UUID | str) -> int:
  """countReminderBatchReady: the reminders of the pending daily batch less those a person took out, as its dialog lists them."""
  answer = await read_pending_reminder_batch(session, _uuid(company_id))
  if not answer["ok"]:
    return log_and_zero("reminder_batch_ready", company_id, RuntimeError(answer["error"]["message"]))
  return len(answer["batch"]["items"]) if answer["batch"] else 0


# Deadlines and proposals --------------------------------------------------------------------------------------------------------------


async def count_deadlines_needing_action(session: AsyncSession, company_id: UUID | str) -> int:
  source = f"deadlines WHERE {_COMPANY} AND {OPEN_DEADLINES_SQL} AND status IN ('action_needed', 'overdue')"
  return await count_rows(session, "deadline_action", company_id, source)


async def count_pending_operations(session: AsyncSession, company_id: UUID | str) -> int:
  """countPendingOperations: the staged operations waiting for review. The daily batches and the system's suggestions have rows of their
  own."""
  return await count_rows(
    session,
    "pending_operations",
    company_id,
    f"pending_operations WHERE {_COMPANY} AND status = 'pending' AND operation_type <> ALL(:batches) AND actor_type <> 'system'",
    batches=list(DAILY_BATCH_TYPES),
  )
