"""Every worklist count of a company in one answer (port of src/lib/worklist/aggregate.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.suggestions.list import list_open_suggestions
from api.agent.worklist import categories
from api.agent.worklist.inbox_companions import inbox_companion_ids
from api.agent.worklist.types import WorklistCategory, WorklistCounts
from api.arkiv.flag import is_arkiv_brain_enabled, is_arkiv_section_enabled
from api.common.switches.booking_screen_switch import is_booking_screen_enabled
from api.documents.inkorg_flag import inbox_href, is_inkorg_v2_enabled

type Row = Mapping[str, Any]

# "Not read yet" for the reads that answer None when nothing is due.
NOT_READ: Final = cast("Row | None", object())

# One thing to do however many invoices or payments it holds: one grouped row, one payment run, one visit to Betalningar.
_GROUPED: Final[tuple[WorklistCategory, ...]] = ("overdue_invoice", "attested_to_pay", "payments_to_sign")


async def get_worklist_counts(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  user_id: UUID | str | None = None,
  suggested_matches: Sequence[Row] | None = None,
  expense_payouts_due: Sequence[Row] | None = None,
  skattekonto_payment_due: Row | None = NOT_READ,
  missing_underlag: Row | None = None,
  bank_switch_due: Sequence[Row] | None = None,
  payments_verification_due: Row | None = NOT_READ,
  supplier_payee_changes_due: Sequence[Row] | None = None,
  payments_failed_due: Sequence[Row] | None = None,
  open_suggestions: Sequence[Row] | None = None,
  documents_to_sign: Sequence[Row] | None = None,
  attested_to_pay_due: Row | None = NOT_READ,
  payments_to_sign_due: Row | None = NOT_READ,
) -> WorklistCounts:
  """getWorklistCounts. Each count is a bounded query that answers 0 when it fails, and `incomplete` then says so, so
  this is safe on every render.

  A read the caller already made (Hem shows the rows) is passed in and counted instead of a second scan; None there means "not read",
  except for the four that default to NOT_READ, where None means "nothing due". `user_id` is whose per-person work (documents_to_sign)
  to count when no list is passed. `total` is the number of distinct things to do: suggested_match is a fast path over transactions
  book_transaction already counts, so it is left out.
  """
  company = str(company_id)
  # The Dokument rows lead into the section and the brain rows into Granska and Avtal: a row whose page is a 404 for this company is not
  # counted.
  section = is_arkiv_section_enabled(company)
  brain = is_arkiv_brain_enabled(company)
  # With the booking screen, Hem's Att bokföra row counts what the list holds.
  to_book = is_booking_screen_enabled(company)
  scope = (session, company_id)

  with categories.watch_count_failures() as failed:
    # The decision row and the daily batch row count an invoice once.
    collection = await categories.count_collection_decisions_and_batch(*scope)
    # One read gives the grouped row's facts and its count.
    overdue = await categories.get_overdue_invoices_due(*scope)
    counts: dict[WorklistCategory, int] = {
      "book_transaction": await categories.count_unbooked_transactions(*scope),
      "book_skattekonto": await categories.count_unbooked_skattekonto_rows(*scope),
      "inbox_document": await categories.count_inbox_documents(*scope, companion_ids=inbox_companion_ids(*scope)),
      "suggested_match": await categories.count_suggested_matches(*scope) if suggested_matches is None else len(suggested_matches),
      "supplier_invoice_approval": await categories.count_supplier_invoices_awaiting_approval(*scope),
      "verifikat_missing_document": await categories.count_verifikat_missing_document(*scope) if missing_underlag is None else missing_underlag["total"],
      "overdue_invoice": overdue["count"] if overdue else 0,
      "deadline_action": await categories.count_deadlines_needing_action(*scope),
      "pending_operations": await categories.count_pending_operations(*scope),
      "suggestion": len(await list_open_suggestions(*scope) if open_suggestions is None else open_suggestions),
      "reconciliation_due": await categories.count_reconciliation_due(*scope),
      "expense_payout": await categories.count_expense_payouts_due(*scope) if expense_payouts_due is None else len(expense_payouts_due),
      "skattekonto_payment_due": (
        await categories.count_skattekonto_payment_due(*scope) if skattekonto_payment_due is NOT_READ else int(skattekonto_payment_due is not None)
      ),
      "document_relevance": await categories.count_held_documents(*scope) if section else 0,
      "document_unclassified": await categories.count_unclassified_documents(*scope) if section else 0,
      "document_field_review": await categories.count_document_field_reviews(*scope) if brain else 0,
      "agreement_payment_missed": await categories.count_missed_agreement_payments(*scope) if brain else 0,
      "arkiv_finding": await categories.count_arkiv_findings(*scope) if brain else 0,
      "peppol_delivery_failed": await categories.count_failed_peppol_deliveries(*scope),
      "collection_decision": collection.decision,
      "collection_attention": await categories.count_collection_attention(*scope),
      "collection_settlements_to_book": await categories.count_collection_settlements_to_book(*scope),
      "collected_payments_to_book": await categories.count_collected_payments_to_book(*scope),
      "collection_batch_ready": collection.batch_ready,
      "reminder_batch_ready": await categories.count_reminder_batch_ready(*scope),
      "bank_switch": await categories.count_bank_switch_due(*scope) if bank_switch_due is None else len(bank_switch_due),
      "payments_verification_renewal": (
        await categories.count_payments_verification_due(*scope) if payments_verification_due is NOT_READ else int(payments_verification_due is not None)
      ),
      "supplier_payee_change": (
        await categories.count_supplier_payee_changes_due(*scope) if supplier_payee_changes_due is None else len(supplier_payee_changes_due)
      ),
      "documents_to_sign": (
        len(documents_to_sign) if documents_to_sign is not None else await categories.count_documents_to_sign(*scope, user_id) if user_id is not None else 0
      ),
      "payment_failed": await categories.count_payments_failed_due(*scope) if payments_failed_due is None else len(payments_failed_due),
      "attested_to_pay": (
        await categories.count_attested_to_pay_due(*scope)
        if attested_to_pay_due is NOT_READ
        else attested_to_pay_due["count"]
        if attested_to_pay_due is not None
        else 0
      ),
      "payments_to_sign": (
        await categories.count_payments_to_sign_due(*scope)
        if payments_to_sign_due is NOT_READ
        else payments_to_sign_due["count"]
        if payments_to_sign_due is not None
        else 0
      ),
    }
    bank_rows = await categories.count_open_bank_rows(*scope) if to_book else 0
    found_pairs = await categories.count_found_pairs(*scope) if to_book else 0

  answer: WorklistCounts = {
    "counts": counts,
    "total": sum(min(count, 1) if name in _GROUPED else count for name, count in counts.items() if name != "suggested_match"),
    "overdueInvoices": overdue if counts["overdue_invoice"] > 0 else None,
    "inboxHref": inbox_href(is_inkorg_v2_enabled(company)),
  }
  if to_book:
    answer["toBook"] = {"bankRows": bank_rows, "foundPairs": found_pairs}
  # Only when true, so a complete payload keeps its shape.
  if failed:
    answer["incomplete"] = True
  return answer
