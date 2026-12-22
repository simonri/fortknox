"""Inbox-underlag lifecycle for booked bank transactions (port of src/lib/transactions/inbox-underlag.ts, ported early
by banking.api.01).

An invoice_inbox_items row leaves the active inbox only when a journal entry consumes it (created_journal_entry_id or
created_supplier_invoice_id). Every booking and attach path shares this module:

- resolve_booked_journal_entry_ids: which verifikat anchors each transaction (journal_entry_id, then the bulk-book
  transaction_voucher_links shape).
- propagate_underlag_for_booked_transaction: anchor the transaction's pinned document and the matched items'
  documents to the verifikat (BFL 5 kap 6 §), stamping created_journal_entry_id on the items.
- complete_inbox_items_for_booked_transaction: the attach-time entry point.

Everything here is best-effort by contract: the verifikat is already posted when these run, so a failure is logged
and repaired by re-running, never allowed to roll back a compliant booking.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.link_basis import LinkBasisColumns, scope_free_link_basis_columns
from api.common.js_error import error_message

log = structlog.get_logger("transactions/inbox-underlag")

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))

UnderlagAnchoring = Literal["anchored", "unlinked", "unlinked_locked", "anchored_elsewhere"]


class UnderlagAnchoringResult(TypedDict):
  status: UnderlagAnchoring
  document_journal_entry_id: str | None


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


def _db_message(e: DBAPIError) -> str:
  return str(e.orig)


async def resolve_booked_journal_entry_ids(session: AsyncSession, company_id: UUID | str, tx_ids: Sequence[str]) -> dict[str, str]:
  """Each booked transaction id -> the journal entry that anchors it: transactions.journal_entry_id first, then
  transaction_voucher_links. Unbooked transactions are absent. A failed read logs and answers what it had."""
  result: dict[str, str] = {}
  if not tx_ids:
    return result
  try:
    async with session.begin_nested():
      txs = (
        await session.execute(
          text("SELECT id, journal_entry_id FROM transactions WHERE id = ANY(:ids) AND company_id = :c").bindparams(_IDS),
          {"ids": [str(t) for t in tx_ids], "c": company_id},
        )
      ).all()
  except DBAPIError as e:
    log.error("Failed to resolve transactions for booked-entry lookup", company_id=str(company_id), error=_db_message(e))  # noqa: TRY400
    return result
  unbooked: list[str] = []
  for tx in txs:
    if tx.journal_entry_id:
      result[str(tx.id)] = str(tx.journal_entry_id)
    else:
      unbooked.append(str(tx.id))
  if not unbooked:
    return result
  for tx_id, journal_entry_id in (await resolve_voucher_linked_entry_ids(session, company_id, unbooked)).items():
    result.setdefault(tx_id, journal_entry_id)
  return result


async def resolve_voucher_linked_entry_ids(session: AsyncSession, company_id: UUID | str, tx_ids: Sequence[str]) -> dict[str, str]:
  """The transaction_voucher_links leg alone: transaction id -> the first linked verifikat."""
  result: dict[str, str] = {}
  if not tx_ids:
    return result
  try:
    async with session.begin_nested():
      links = (
        await session.execute(
          text("SELECT transaction_id, journal_entry_id FROM transaction_voucher_links WHERE transaction_id = ANY(:ids) AND company_id = :c").bindparams(_IDS),
          {"ids": [str(t) for t in tx_ids], "c": company_id},
        )
      ).all()
  except DBAPIError as e:
    log.error("Failed to resolve voucher links for booked-entry lookup", company_id=str(company_id), error=_db_message(e))  # noqa: TRY400
    return result
  for link in links:
    result.setdefault(str(link.transaction_id), str(link.journal_entry_id))
  return result


async def resolve_underlag_anchoring(session: AsyncSession, company_id: UUID | str, items: Sequence[Mapping[str, Any]]) -> dict[str, UnderlagAnchoringResult]:
  """Inbox item id -> whether its underlag references the verifikat that booked its transaction (`{id,
  document_id, journalEntryId}` items). 'anchored' (or no document), 'unlinked', 'unlinked_locked' (the verifikat's
  period is closed or locked) or 'anchored_elsewhere'. Items whose document row cannot be read are absent."""
  result: dict[str, UnderlagAnchoringResult] = {}
  with_document: list[Mapping[str, Any]] = []
  for item in items:
    if item.get("document_id"):
      with_document.append(item)
    else:
      result[str(item["id"])] = {"status": "anchored", "document_journal_entry_id": None}
  if not with_document:
    return result

  doc_ids = list(dict.fromkeys(str(i["document_id"]) for i in with_document))
  try:
    async with session.begin_nested():
      docs = (
        await session.execute(
          text("SELECT id, journal_entry_id FROM document_attachments WHERE id = ANY(:ids) AND company_id = :c").bindparams(_IDS),
          {"ids": doc_ids, "c": company_id},
        )
      ).all()
  except DBAPIError as e:
    log.error("Failed to resolve document anchoring for inbox items", company_id=str(company_id), error=_db_message(e))  # noqa: TRY400
    return result
  entry_by_doc = {str(d.id): _s(d.journal_entry_id) for d in docs}
  unlinked: list[Mapping[str, Any]] = []
  for item in with_document:
    doc_id = str(item["document_id"])
    if doc_id not in entry_by_doc:
      continue  # unreadable row: unknown, not anchored
    current = entry_by_doc[doc_id]
    status: UnderlagAnchoring = "unlinked" if current is None else "anchored" if current == str(item["journalEntryId"]) else "anchored_elsewhere"
    if status == "unlinked":
      unlinked.append(item)
    result[str(item["id"])] = {"status": status, "document_journal_entry_id": current}
  if not unlinked:
    return result

  locked = await _resolve_locked_journal_entry_ids(session, company_id, list(dict.fromkeys(str(i["journalEntryId"]) for i in unlinked)))
  for item in unlinked:
    if str(item["journalEntryId"]) in locked:
      result[str(item["id"])] = {"status": "unlinked_locked", "document_journal_entry_id": None}
  return result


async def _resolve_locked_journal_entry_ids(session: AsyncSession, company_id: UUID | str, entry_ids: Sequence[str]) -> set[str]:
  """Which verifikat sit in a closed or locked fiscal period (enforce_period_lock_documents' check). A read error
  yields an empty set."""
  locked: set[str] = set()
  if not entry_ids:
    return locked
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            SELECT je.id, fp.is_closed, fp.locked_at
              FROM journal_entries je LEFT JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
             WHERE je.id = ANY(:ids) AND je.company_id = :c
          """).bindparams(_IDS),
          {"ids": list(entry_ids), "c": company_id},
        )
      ).all()
  except DBAPIError as e:
    log.error("Failed to resolve period lock state for inbox underlag anchoring", company_id=str(company_id), error=_db_message(e))  # noqa: TRY400
    return locked
  for row in rows:
    if row.is_closed or row.locked_at:
      locked.add(str(row.id))
  return locked


async def _anchor_document_to_journal_entry(
  session: AsyncSession, company_id: UUID | str, document_id: str, journal_entry_id: str, log_context: Mapping[str, Any], link_basis: LinkBasisColumns
) -> bool:
  """Anchor one document to the verifikat: already there is a no-op, anchored elsewhere is never stolen, a failed
  link is reported. True when the document ends up referencing the verifikat. `link_basis` is why it does."""
  try:
    async with session.begin_nested():
      current = (
        await session.execute(
          text("SELECT journal_entry_id FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": document_id, "c": company_id}
        )
      ).scalar_one_or_none()
  except DBAPIError:
    current = None
  current_id = _s(current)
  if current_id == journal_entry_id:
    return True
  if current_id is not None:
    log.warning(
      "Document already anchored to another verifikat; leaving it",
      **log_context,
      document_id=document_id,
      document_journal_entry_id=current_id,
      journal_entry_id=journal_entry_id,
    )
    return False
  try:
    await link_to_journal_entry(session, company_id, document_id, journal_entry_id, link_basis)
  except Exception as err:
    log.error("Failed to link document to journal entry", **log_context, document_id=document_id, journal_entry_id=journal_entry_id, error=error_message(err))  # noqa: TRY400
    return False
  return True


async def propagate_underlag_for_booked_transaction(session: AsyncSession, company_id: UUID | str, tx_id: str, journal_entry_id: str) -> None:
  """Propagate the underlag onto the verifikat that booked a transaction: anchor the transaction's pinned document,
  then each matched, unconsumed inbox item's document, stamping the item's created_journal_entry_id only once its
  underlag is settled (so a failed link stays visible to a re-run). Errors are logged, never raised."""
  try:
    try:
      async with session.begin_nested():
        pinned = (
          await session.execute(text("SELECT document_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": tx_id, "c": company_id})
        ).scalar_one_or_none()
    except DBAPIError:
      pinned = None
    if pinned:
      await _anchor_document_to_journal_entry(
        session,
        company_id,
        str(pinned),
        journal_entry_id,
        {"transaction_id": tx_id, "source": "transaction_pin"},
        # Follows from the document pinned to the bank row and the row's booking.
        scope_free_link_basis_columns("system_derived", {"rule_id": "bank_row_document_pin"}),
      )

    try:
      async with session.begin_nested():
        matched = (
          await session.execute(
            text("""
              SELECT id, document_id FROM invoice_inbox_items
               WHERE company_id = :c AND matched_transaction_id = CAST(:t AS uuid)
                 AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
            """),
            {"c": company_id, "t": tx_id},
          )
        ).all()
    except DBAPIError:
      matched = []
    for inbox in matched:
      settled = True
      if inbox.document_id:
        settled = await _anchor_document_to_journal_entry(
          session,
          company_id,
          str(inbox.document_id),
          journal_entry_id,
          {"inbox_item_id": str(inbox.id), "source": "inbox_match"},
          # Follows from the inbox item matched to the bank row and the row's booking.
          scope_free_link_basis_columns("system_derived", {"rule_id": "inbox_item_bank_row_match"}),
        )
      if not settled:
        continue
      try:
        async with session.begin_nested():
          await session.execute(
            text("UPDATE invoice_inbox_items SET created_journal_entry_id = :je WHERE id = :id AND company_id = :c AND created_journal_entry_id IS NULL"),
            {"je": journal_entry_id, "id": inbox.id, "c": company_id},
          )
      except DBAPIError as e:
        log.error(  # noqa: TRY400
          "Failed to stamp inbox item created_journal_entry_id", inbox_item_id=str(inbox.id), journal_entry_id=journal_entry_id, error=_db_message(e)
        )
  except Exception as err:
    log.error("Failed to propagate underlag from matched inbox items", error=error_message(err))  # noqa: TRY400


_UNSET: Any = object()


async def complete_inbox_items_for_booked_transaction(
  session: AsyncSession, company_id: UUID | str, tx_id: str, *, direct_journal_entry_id: str | None = _UNSET
) -> str | None:
  """Attach-time entry point: when the transaction is already booked, resolve the anchoring verifikat and complete
  its matched inbox items against it. A caller that already read transactions.journal_entry_id passes it as
  `direct_journal_entry_id` (None meaning the column is null; the voucher-link fallback still runs). The verifikat's
  id, or None when the transaction is not booked."""
  if direct_journal_entry_id is not _UNSET:
    journal_entry_id = direct_journal_entry_id or (await resolve_voucher_linked_entry_ids(session, company_id, [tx_id])).get(tx_id)
  else:
    journal_entry_id = (await resolve_booked_journal_entry_ids(session, company_id, [tx_id])).get(tx_id)
  if not journal_entry_id:
    return None
  await propagate_underlag_for_booked_transaction(session, company_id, tx_id, journal_entry_id)
  return journal_entry_id
