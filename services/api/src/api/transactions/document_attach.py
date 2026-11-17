"""Pin a document (underlag) to a bank transaction, and take it off again (port of
src/lib/transactions/document-attach.ts, ported early by banking.api.01). One implementation behind the dashboard
route, the v1 operations and the MCP approval of attach_document_to_transaction.

Attach:
- both rows must belong to the company;
- a pinned document that is already räkenskapsinformation (linked to a verifikat) is never replaced;
- a document that is the underlag of another verifikat is refused; the same verifikat (directly or through a
  bulk-book voucher link) is an idempotent re-attach;
- on a booked transaction the link propagates to document_attachments.journal_entry_id at once (BFL 5 kap 6 §),
  and a failed propagation is an error, never a silent success;
- the inbox item the document came from is marked matched, and completed against the anchoring verifikat when the
  transaction is already booked;
- replacing a document is logged as a rättelse (BFL 5 kap 5 §).

Detach:
- refused once the pinned document is linked to a verifikat;
- the inbox back-link is released first, then the pin is cleared with a compare-and-set.

A dry run reads and checks; it writes nothing.
"""

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.cash_accounts.manage import CashAccountOperationContext as OperationContext
from api.common.db_error import error_cause_tag
from api.invoices.service import OperationOutcome
from api.transactions.inbox_underlag import complete_inbox_items_for_booked_transaction, resolve_voucher_linked_entry_ids

__all__ = ["attach_document_to_transaction", "detach_document_from_transaction"]

_PERIOD_LOCKED = re.compile(r"locked\/closed fiscal period|Bokföringen är låst", re.IGNORECASE)


def _tx_not_found() -> OperationOutcome:
  return OperationOutcome(ok=False, code="TX_CATEGORIZE_TX_NOT_FOUND")


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _is_immutability_error(error: DBAPIError) -> bool:
  return "BFL_DOCUMENT_IMMUTABILITY" in str(error.orig)


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


async def _one(ctx: OperationContext, sql: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """`.maybeSingle()`: the row or None, and the error a failed read (a malformed id is a cast error) answered."""
  try:
    async with ctx.session.begin_nested():
      row = (await ctx.session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError as e:
    return None, e
  return (dict(row) if row else None), None


async def attach_document_to_transaction(ctx: OperationContext, transaction_id: str, document_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Pin document_id to the transaction. Attaching the document already pinned is a no-op success; another one
  replaces the pin (logged as a rättelse) unless the current one is räkenskapsinformation. Success data
  `{transaction_id, document_id, previous_document_id, journal_entry_id}`."""
  session, company_id = ctx.session, ctx.company_id
  tx, tx_error = await _one(
    ctx, "SELECT id, document_id, journal_entry_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id}
  )
  if tx_error or not tx:
    return _tx_not_found()

  previous_document_id = _s(tx["document_id"])
  if previous_document_id and previous_document_id != document_id:
    existing, existing_error = await _one(
      ctx, "SELECT journal_entry_id FROM document_attachments WHERE id = :id AND company_id = :c", {"id": previous_document_id, "c": company_id}
    )
    if existing_error:
      return _failed(existing_error)
    if existing and existing["journal_entry_id"]:
      return OperationOutcome(ok=False, code="DOC_ATTACH_REPLACES_POSTED", details={"previous_document_id": previous_document_id})

  document, doc_error = await _one(
    ctx,
    "SELECT id, file_name, journal_entry_id FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": document_id, "c": company_id},
  )
  if doc_error or not document:
    return OperationOutcome(ok=False, code="DOC_NOT_FOUND")

  tx_journal_entry_id = _s(tx["journal_entry_id"])
  doc_journal_entry_id = _s(document["journal_entry_id"])
  if doc_journal_entry_id and doc_journal_entry_id != tx_journal_entry_id:
    voucher_linked = await resolve_voucher_linked_entry_ids(session, company_id, [transaction_id])
    if doc_journal_entry_id != voucher_linked.get(transaction_id):
      return OperationOutcome(ok=False, code="DOC_ATTACH_OTHER_VERIFIKAT", details={"journal_entry_id": doc_journal_entry_id})

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "transaction_id": transaction_id,
        "document_id": document_id,
        "document_file_name": document["file_name"],
        "previous_document_id": previous_document_id,
        "replaces_document": previous_document_id is not None and previous_document_id != document_id,
        "transaction_booked": tx_journal_entry_id is not None,
        "journal_entry_id": tx_journal_entry_id,
      },
    )

  # UPDATE ... RETURNING: the journal_entry_id we propagate against reflects any categorize that committed first.
  try:
    async with session.begin_nested():
      post_update = (
        (
          await session.execute(
            text("UPDATE transactions SET document_id = :d WHERE id = :id AND company_id = :c RETURNING journal_entry_id"),
            {"d": document_id, "id": transaction_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    if _is_immutability_error(e):
      return OperationOutcome(ok=False, code="DOC_ATTACH_REPLACES_POSTED", details={"previous_document_id": previous_document_id})
    ctx.log.error("attach document: transaction update failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did
    return _failed(e)
  if post_update is None:
    return _tx_not_found()

  # The inbox item this document came from reads "Kopplad" from now on. Best-effort.
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE invoice_inbox_items SET matched_transaction_id = :t
           WHERE document_id = :d AND company_id = :c AND matched_transaction_id IS NULL AND created_supplier_invoice_id IS NULL
        """),
        {"t": transaction_id, "d": document_id, "c": company_id},
      )
  except DBAPIError as e:
    ctx.log.error("attach document: inbox back-link failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did

  # Booked transaction: the verifikat references its underlag at once. The period-lock trigger raises on any
  # journal_entry_id write, even a same-value rewrite, so an idempotent re-attach skips it.
  journal_entry_id = _s(post_update["journal_entry_id"])
  if journal_entry_id and doc_journal_entry_id != journal_entry_id:
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id AND company_id = :c"),
          {"je": journal_entry_id, "id": document_id, "c": company_id},
        )
    except DBAPIError as e:
      if _PERIOD_LOCKED.search(str(e.orig)):
        # The pin (and the inbox back-link) persisted; only the verifikat link was blocked.
        return OperationOutcome(ok=False, code="DOC_ATTACH_PERIOD_LOCKED", details={"journal_entry_id": journal_entry_id})
      ctx.log.error("attach document: propagation to the verifikat failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did
      return OperationOutcome(ok=False, code="DOC_ATTACH_PROPAGATION_FAILED", details={"journal_entry_id": journal_entry_id})

  effective_journal_entry_id = await complete_inbox_items_for_booked_transaction(session, company_id, transaction_id, direct_journal_entry_id=journal_entry_id)

  # Rättelse trail (BFL 5 kap 5 §): a replaced document stays traceable.
  if previous_document_id and previous_document_id != document_id:
    try:
      await append_processing_history_with_session(
        session,
        AppendEventInput(
          company_id=company_id,
          correlation_id=transaction_id,
          aggregate_type="BankTransaction",
          aggregate_id=transaction_id,
          event_type="TransactionDocumentReplaced",
          payload={
            "transaction_id": transaction_id,
            "previous_document_id": previous_document_id,
            "new_document_id": document_id,
            "journal_entry_id": effective_journal_entry_id,
          },
          actor={"type": "user", "id": str(ctx.user_id)},
          occurred_at=datetime.now(UTC),
        ),
      )
    except Exception as log_err:
      ctx.log.error("attach document: rättelse event failed", error=str(log_err))  # noqa: TRY400 - logged as the TS log.error did

  return OperationOutcome(
    ok=True,
    data={
      "transaction_id": transaction_id,
      "document_id": document_id,
      "previous_document_id": previous_document_id,
      "journal_entry_id": effective_journal_entry_id,
    },
  )


async def detach_document_from_transaction(ctx: OperationContext, transaction_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Take the document off a transaction that is not booked against it. A transaction with no document answers
  success. Success data `{transaction_id, document_id: None, detached_document_id}`."""
  session, company_id = ctx.session, ctx.company_id
  tx, fetch_error = await _one(
    ctx, "SELECT id, document_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id}
  )
  if fetch_error or not tx:
    return _tx_not_found()

  pinned_document_id = _s(tx["document_id"])
  if pinned_document_id:
    doc, doc_error = await _one(
      ctx, "SELECT journal_entry_id FROM document_attachments WHERE id = :id AND company_id = :c", {"id": pinned_document_id, "c": company_id}
    )
    if doc_error:
      return _failed(doc_error)
    if doc and doc["journal_entry_id"]:
      return OperationOutcome(ok=False, code="DOC_DETACH_POSTED", details={"document_id": pinned_document_id})

  if dry_run:
    try:
      async with session.begin_nested():
        items = (
          await session.execute(
            text("SELECT id FROM invoice_inbox_items WHERE company_id = :c AND matched_transaction_id = :t AND created_journal_entry_id IS NULL"),
            {"c": company_id, "t": transaction_id},
          )
        ).all()
    except DBAPIError as e:
      return _failed(e)
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "transaction_id": transaction_id,
        "document_id": pinned_document_id,
        "would_detach": pinned_document_id is not None,
        "released_inbox_item_ids": [str(i.id) for i in items],
      },
    )

  # Step 1: release the inbox back-link before the pin, else the next booking anchors the detached document.
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          """UPDATE invoice_inbox_items SET matched_transaction_id = NULL
              WHERE company_id = :c AND matched_transaction_id = :t AND created_journal_entry_id IS NULL"""
        ),
        {"c": company_id, "t": transaction_id},
      )
  except DBAPIError as e:
    # Coded cause only: raw driver messages can quote row values.
    ctx.log.error("detach document: inbox unlink failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did
    return OperationOutcome(ok=False, code="DOC_DETACH_INBOX_UNLINK_FAILED")

  # Step 2: clear the pin only if it is still the document read above (or still empty).
  pin_predicate = "document_id = :d" if pinned_document_id else "document_id IS NULL"
  try:
    async with session.begin_nested():
      cleared = (
        await session.execute(
          text(f"UPDATE transactions SET document_id = NULL WHERE id = :id AND company_id = :c AND {pin_predicate} RETURNING id"),
          {"id": transaction_id, "c": company_id, "d": pinned_document_id},
        )
      ).first()
  except DBAPIError as e:
    if _is_immutability_error(e):
      return OperationOutcome(ok=False, code="DOC_DETACH_POSTED", details={"document_id": pinned_document_id})
    ctx.log.error("detach document: transaction update failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did
    return _failed(e)
  if cleared is None:
    return OperationOutcome(ok=False, code="DOC_DETACH_CONCURRENT")

  return OperationOutcome(ok=True, data={"transaction_id": transaction_id, "document_id": None, "detached_document_id": pinned_document_id})
