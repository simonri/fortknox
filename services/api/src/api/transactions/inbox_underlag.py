"""Inbox-underlag lifecycle for booked bank transactions (port of src/lib/transactions/inbox-underlag.ts, ported early
by banking.api.01).

An invoice_inbox_items row leaves the active inbox only when a journal entry consumes it (created_journal_entry_id or
created_supplier_invoice_id). Every booking and attach path shares this module:

- resolve_booked_journal_entry_ids: which verifikat anchors each transaction (journal_entry_id, then the bulk-book
  transaction_voucher_links shape).
- propagate_underlag_for_booked_transaction: anchor the transaction's pinned document and the matched items'
  documents to the verifikat (BFL 5 kap 6 §), stamping created_journal_entry_id on the items.
- complete_inbox_items_for_booked_transaction: the attach-time entry point.
- stamp_inbox_items_for_linked_document / stamp_new_inbox_item_if_document_linked: the inbox items a document linked
  outside a bank row came from.
- complete_inbox_item_on_entry: one item onto a verifikat that already books its purchase, with no bank row.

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

from api.bookkeeping import service as bookkeeping_service
from api.bookkeeping.document_service import link_to_journal_entry
from api.common.js_error import error_message
from api.documents.inkorg_pairs import pair_inbox_items
from api.documents.inkorg_pairs_read import PairableRow, read_delivery_siblings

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

  locked = await locked_journal_entry_ids(session, company_id, list(dict.fromkeys(str(i["journalEntryId"]) for i in unlinked)))
  for item in unlinked:
    if str(item["journalEntryId"]) in locked:
      result[str(item["id"])] = {"status": "unlinked_locked", "document_journal_entry_id": None}
  return result


async def locked_journal_entry_ids(session: AsyncSession, company_id: UUID | str, entry_ids: Sequence[str]) -> set[str]:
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
  session: AsyncSession, company_id: UUID | str, document_id: str, journal_entry_id: str, log_context: Mapping[str, Any], link_basis: Mapping[str, Any]
) -> bool:
  """Anchor one document to the verifikat: already there is a no-op, anchored elsewhere is never stolen, a superseded
  version stays off, a failed link is reported. True when the document ends up referencing the verifikat. `link_basis`
  ({basis, evidence?}) is why it does (document_attachments.link_basis)."""
  try:
    async with session.begin_nested():
      current = (
        await session.execute(
          text("SELECT journal_entry_id, is_current_version FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {"id": document_id, "c": company_id},
        )
      ).one_or_none()
  except DBAPIError:
    current = None
  current_id = _s(current.journal_entry_id) if current else None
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
  if current and current.is_current_version is False:
    log.warning("Document is a superseded version; leaving it off the verifikat", **log_context, document_id=document_id, journal_entry_id=journal_entry_id)
    return False
  try:
    await link_to_journal_entry(session, company_id, document_id, journal_entry_id, link_basis=bookkeeping_service.link_basis_columns_for(link_basis))
  except Exception as err:
    log.error("Failed to link document to journal entry", **log_context, document_id=document_id, journal_entry_id=journal_entry_id, error=error_message(err))  # noqa: TRY400
    return False
  return True


async def stamp_inbox_items_for_linked_document(
  session: AsyncSession, company_id: UUID | str, document_id: str, journal_entry_id: str, *, expect_inbox_item: bool = True
) -> None:
  """After a document is linked to a verifikat, stamp the inbox item(s) it came from so the inbox reads "handled": the
  read surfaces derive "done" from the item's own link columns. A compare-and-set on the null link columns, so a
  concurrent claim stays. Zero rows is the quiet outcome (no inbox row, or already claimed), logged unless the caller
  says a document without an inbox row is the normal case (a transaction's pinned document). Best effort: the link is
  committed and inbox bookkeeping must not roll it back."""
  context = {"documentId": document_id, "journalEntryId": journal_entry_id}
  try:
    async with session.begin_nested():
      stamped = (
        await session.execute(
          text("""
            UPDATE invoice_inbox_items SET created_journal_entry_id = CAST(:je AS uuid)
             WHERE document_id = CAST(:d AS uuid) AND company_id = :c AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
            RETURNING id
          """),
          {"je": journal_entry_id, "d": document_id, "c": company_id},
        )
      ).all()
  except DBAPIError as e:
    log.warning("Failed to mark inbox item handled after document link (link still committed)", **context, error=_db_message(e))
    return
  if not stamped and expect_inbox_item:
    log.warning("No inbox item stamped after document link: document has no inbox row or it was already claimed", **context)


async def stamp_new_inbox_item_if_document_linked(session: AsyncSession, company_id: UUID | str, document_id: str) -> str | None:
  """Stamp a just-created inbox item whose document a verifikat already holds, and answer that verifikat: an agent may
  have linked the reserved document while the upload's extraction still ran, finding no inbox row to stamp. Read after
  the insert, not before: a link that commits after this read stamps the row itself."""
  try:
    async with session.begin_nested():
      held = (
        await session.execute(
          text("SELECT journal_entry_id FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": document_id, "c": company_id}
        )
      ).scalar_one_or_none()
  except DBAPIError as e:
    log.warning("Failed to read document link after inbox item insert", documentId=document_id, error=_db_message(e))
    return None
  journal_entry_id = _s(held)
  if journal_entry_id is None:
    return None
  await stamp_inbox_items_for_linked_document(session, company_id, document_id, journal_entry_id)
  return journal_entry_id


async def _matched_open_items(session: AsyncSession, company_id: UUID | str, tx_id: str) -> list[PairableRow]:
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("""
          SELECT id::text AS id, status, source, document_id::text AS document_id, resend_email_id, channel_context, kind_hint, extracted_data,
                 routed_to_arkiv_at, matched_transaction_id::text AS matched_transaction_id, created_supplier_invoice_id, created_journal_entry_id
            FROM invoice_inbox_items
           WHERE company_id = :c AND matched_transaction_id = CAST(:t AS uuid)
             AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
        """),
        {"c": company_id, "t": tx_id},
      )
      return [dict(r) for r in rows.mappings().all()]
  except DBAPIError:
    return []


async def propagate_underlag_for_booked_transaction(session: AsyncSession, company_id: UUID | str, tx_id: str, journal_entry_id: str) -> None:
  """Propagate the underlag onto the verifikat that booked a transaction (BFL 7 kap: a verifikation without its underlag
  otherwise exists though the user linked one):
  1. anchor the transaction's own pinned document, and stamp the inbox item it came from;
  2. anchor each matched, unconsumed inbox item's document, stamping the item's created_journal_entry_id only once its
     underlag is settled (so a failed link stays visible to a re-run);
  3. an invoice stamped here that came with its receipt as one purchase (documents.inkorg_pairs) takes the receipt along.
  Errors are logged, never raised: the verifikation is posted, and re-running this repairs the link."""
  from api.documents.inbox_item_claim import claim_inbox_item_for_entry  # lazy: imports the engine, which imports this module

  try:
    try:
      async with session.begin_nested():
        pinned = (
          await session.execute(text("SELECT document_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": tx_id, "c": company_id})
        ).scalar_one_or_none()
    except DBAPIError:
      pinned = None
    if pinned and await _anchor_document_to_journal_entry(
      session,
      company_id,
      str(pinned),
      journal_entry_id,
      {"transaction_id": tx_id, "source": "transaction_pin"},
      # Follows from the document pinned to the bank row and the row's booking.
      {"basis": "system_derived", "evidence": {"rule_id": "bank_row_document_pin"}},
    ):
      await stamp_inbox_items_for_linked_document(session, company_id, str(pinned), journal_entry_id, expect_inbox_item=False)

    stamped: list[PairableRow] = []
    for inbox in await _matched_open_items(session, company_id, tx_id):
      if inbox["document_id"] and not await _anchor_document_to_journal_entry(
        session,
        company_id,
        inbox["document_id"],
        journal_entry_id,
        {"inbox_item_id": inbox["id"], "source": "inbox_match"},
        # Follows from the inbox item matched to the bank row and the row's booking.
        {"basis": "system_derived", "evidence": {"rule_id": "inbox_item_bank_row_match"}},
      ):
        continue
      # The verifikat books the bank row, not this item alone, so a lost stamp reverses nothing.
      stamp = await claim_inbox_item_for_entry(session, company_id, inbox["id"], journal_entry_id)
      if stamp["status"] == "failed":
        log.error(
          "Failed to stamp inbox item created_journal_entry_id",
          inbox_item_id=inbox["id"],
          journal_entry_id=journal_entry_id,
          error=stamp["error"].get("message"),
        )
      if stamp["status"] == "claimed":
        stamped.append(inbox)
    for invoice in stamped:
      await _complete_paired_receipt_on_row(session, company_id, invoice, tx_id, journal_entry_id)
  except Exception as err:
    log.error("Failed to propagate underlag from matched inbox items", error=error_message(err))  # noqa: TRY400


async def _complete_paired_receipt_on_row(session: AsyncSession, company_id: UUID | str, invoice: PairableRow, tx_id: str, journal_entry_id: str) -> None:
  """The receipt that came with `invoice` as one purchase, onto the verifikat that booked the invoice's bank row: its
  document linked with the guards every booking path shares, then the item stamped and matched to the row. Nothing when
  the invoice came alone, the receipt is handled already or is matched to another row. Never raises."""
  from api.documents.inbox_item_claim import ClaimOptions, claim_inbox_item_for_entry

  try:
    delivery = await read_delivery_siblings(session, company_id, invoice)
    items = delivery["items"]
    if len(items) < 2:
      return
    # The booked half read as it stood before its stamp: the other half must still be open. Usually the invoice was
    # booked and its receipt follows; a receipt booked first takes its invoice along.
    invoice_id = str(invoice["id"])
    pairing = pair_inbox_items(items, {"arrival_ids": delivery["arrival_ids"], "assume_open": {invoice_id}}).get(invoice_id)
    if not pairing:
      return
    other_id = pairing["receipt_item_id"] if pairing["role"] == "invoice" else pairing["invoice_item_id"]
    receipt = next((item for item in items if str(item["id"]) == other_id), None)
    if receipt is None or (receipt["matched_transaction_id"] and str(receipt["matched_transaction_id"]) != tx_id):
      return
    if receipt["document_id"] and not await _anchor_document_to_journal_entry(
      session,
      company_id,
      str(receipt["document_id"]),
      journal_entry_id,
      {"inbox_item_id": other_id, "source": "inbox_companion"},
      # Follows from the pairing rule and the invoice's booking; nobody chose it apart.
      {"basis": "system_derived", "evidence": {"rule_id": f"inbox_receipt_pair:{pairing['basis']}"}},
    ):
      return
    stamp = await claim_inbox_item_for_entry(session, company_id, other_id, journal_entry_id, ClaimOptions(also={"matched_transaction_id": tx_id}))
    if stamp["status"] == "failed":
      log.error(
        "Failed to stamp the paired receipt on its invoice's verifikat",
        inbox_item_id=other_id,
        journal_entry_id=journal_entry_id,
        error=stamp["error"].get("message"),
      )
  except Exception as err:
    log.warning("Failed to bring the paired receipt onto its invoice's verifikat", inbox_item_id=str(invoice["id"]), error=error_message(err))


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


type ItemOnEntryOutcome = Literal["completed", "not_linked", "taken", "failed"]
"""completed: the item's document references the verifikat (or it has none) and the item is stamped. not_linked: the
document could not be linked (a closed or locked period, a document on another verifikat), nothing stamped. taken: another
verifikat or a supplier invoice holds the item. failed: the stamp write failed."""


async def complete_inbox_item_on_entry(
  session: AsyncSession, company_id: UUID | str, item: Mapping[str, Any], journal_entry_id: str, link_basis: Mapping[str, Any]
) -> ItemOnEntryOutcome:
  """Complete one inbox item (`{id, document_id}`) on a verifikat that already books its purchase: the receipt that came in
  one mail with the invoice booked on it, with no bank row between them (an utlägg, the owner's own money). The same two
  steps as a matched item on its transaction's verifikat: the document is anchored first, and only then is the item
  stamped. Nothing in the verifikat changes. Best effort: never raises."""
  from api.documents.inbox_item_claim import claim_inbox_item_for_entry

  item_id = str(item["id"])
  try:
    if item["document_id"] and not await _anchor_document_to_journal_entry(
      session, company_id, str(item["document_id"]), journal_entry_id, {"inbox_item_id": item_id, "source": "inbox_companion"}, link_basis
    ):
      return "not_linked"
    stamp = await claim_inbox_item_for_entry(session, company_id, item_id, journal_entry_id)
  except Exception as err:
    log.error("Failed to complete companion inbox item", error=error_message(err))  # noqa: TRY400
    return "failed"
  if stamp["status"] == "failed":
    log.error(
      "Failed to stamp companion inbox item created_journal_entry_id",
      inbox_item_id=item_id,
      journal_entry_id=journal_entry_id,
      error=stamp["error"].get("message"),
    )
    return "failed"
  return "completed" if stamp["status"] == "claimed" else "taken"
