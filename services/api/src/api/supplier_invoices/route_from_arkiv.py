"""Arkiv phase 7: the queue is decided by what the document is, not by the door it came through. Port of
src/extensions/general/invoice-inbox/lib/route-from-arkiv.ts (purchasing.api.03, ported early by purchasing.api.01
for the inbox sweep).

Once Arkiv has said what a document is, a receipt or invoice that arrived any other way is queued in Underlag; an
agreement, registration, decision or minutes that arrived through the inbox leaves the queue for its own page in
Arkiv, and can come back if a person retypes it. Nothing here books or deletes anything.

A document leaves Underlag only for a page the company can open: the shelf types documents for every company, but
the Dokument section (where a routed document is shown and retyped) is open only for the companies in
ARKIV_COMPANY_IDS. Outside it the document stays in Underlag, and the sweep brings back what was routed before
(requeue_hidden_routed_items).

Cross-company by design where the TS used the service client (the sweep's two passes); route_classified_document is
scoped to `company_id` at every read and write.
"""

import datetime as dt
import math
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.arkiv import service as arkiv
from api.common.js_json import js_to_number
from api.documents.archive_only import is_archive_only_upload
from api.documents.classify.taxonomy import UNDERLAG_DOC_TYPES
from api.documents.inbox_extraction import carry_reading_to_queued_items
from api.documents.inbox_item_state import WHERE_INBOX_ITEM_FREE, WHERE_INBOX_ITEM_OPEN, is_inbox_item_taken, is_open_inbox_item
from api.documents.inbox_kind import is_own_issued_invoice, resolve_inbox_kind
from api.documents.intake_sources import inbox_source_for_intake, intake_source_from_upload_source
from api.documents.queued_inbox_item import has_queued_or_booked_twin
from api.supplier_invoices.rows import insert_rows, to_json
from api.suppliers.match import match_supplier_id, supplier_identity_from

VOUCHER_TYPES: frozenset[str] = frozenset(UNDERLAG_DOC_TYPES)

# Only a document classified within a day of arriving is put in the queue as new work: an old document a person wants
# booked is booked from Arkiv, not pushed into their queue by a background job (seen 2026-09-25).
QUEUE_NEW_WITHIN_MS = 24 * 60 * 60 * 1000

_BATCH = 500

log = structlog.get_logger("invoice-inbox/route-from-arkiv")


def put_in_underlag_by_a_person(item: dict[str, Any], document_upload_source: str | None) -> bool:
  """A person put it in Underlag by hand (crm#1954): the dashboard's upload door files its item with source 'upload' and
  no door stamp, which every other door writing source 'upload' sets (Arkiv's queueing, MCP, partner and
  digital-mailbox deliveries, api.documents.intake_sources). An 'api' document under such an item is an MCP upload from
  before the MCP tools stamped theirs. The routing leaves such an item in Underlag whatever the model types it: a person
  filed it to be handled there, and only their own type in Dokument moves it."""
  if item.get("source") != "upload" or document_upload_source == "api":
    return False
  context = item.get("channel_context") or {}
  return context.get("intake_source") is None and context.get("channel") is None


type RouteOutcome = Literal[
  "queued", "requeued", "retyped", "already_queued", "booked", "duplicate_of_queued_or_booked", "routed_to_arkiv", "left", "not_found"
]


class RouteFromArkivError(RuntimeError):
  """The TS's `throw new Error('<step> failed: <message>')`."""


def _js_number_of(value: Any) -> float:
  """`Number(value)` for a JSON value."""
  if value is None:
    return 0.0
  if isinstance(value, bool):
    return 1.0 if value else 0.0
  if isinstance(value, int | float):
    return float(value)
  if isinstance(value, str):
    return js_to_number(value)
  return math.nan


def inbox_saw_a_bill(extracted: dict[str, Any] | None, arkiv_type: str) -> bool:
  """A queue item stays in Underlag, whatever Arkiv typed its document, when the inbox reader saw a bill in it: a
  receipt or supplier invoice, or an amount on a government letter or on a document Arkiv could only call "other".
  Where the two readers disagree, a person decides, and a person only sees Underlag. The company's own sales invoice
  stays too (crm#1830): Underlag is where it is linked to the payment it brought in, or dropped. The amount counts
  whatever its sign (crm#1887): a bank's advice of money paid out reads as a negative total, and it is as much a
  verifikat's underlag as a bill is."""
  if not extracted:
    return False
  if is_own_issued_invoice(extracted):
    return True
  kind = extracted.get("documentKind") if isinstance(extracted.get("documentKind"), str) else None
  if kind in ("receipt", "supplier_invoice", "credit_note"):
    return True
  totals = extracted.get("totals")
  raw_total = totals.get("total") if isinstance(totals, dict) else None
  if isinstance(raw_total, int | float) and not isinstance(raw_total, bool):
    total = float(raw_total)
  else:
    total = _js_number_of(raw_total if raw_total is not None else 0)
  if not (math.isfinite(total) and total != 0):
    return False
  return kind == "government_letter" or arkiv_type == "other"


def _kind_hint_for(doc_type: str) -> Literal["receipt", "supplier_invoice"]:
  """A credit note comes from a supplier, so its hint is supplier_invoice."""
  return "receipt" if doc_type == "receipt" else "supplier_invoice"


def persons_answer(doc_type: str, item: dict[str, Any], document_reading: dict[str, Any] | None) -> dict[str, Any] | None:
  """What a person's type in Dokument writes on the open queue item, so Underlag shows what they said: the hint, and
  the reading's label only when the hint alone would still resolve to something else (#2980). None when the item
  already says it. A key left out is the TS's undefined (supabase-js drops it from the update)."""
  hint = _kind_hint_for(doc_type)
  reading = item.get("extracted_data") if item.get("extracted_data") is not None else document_reading
  relabel = reading is not None and reading.get("documentKind") != doc_type and resolve_inbox_kind({"kind_hint": hint, "extracted_data": reading}) != doc_type  # type: ignore[union-attr]
  if item.get("kind_hint") == hint and not relabel:
    return None
  answer: dict[str, Any] = {}
  if item.get("kind_hint") != hint:
    answer["kind_hint"] = hint
  if relabel:
    answer["extracted_data"] = {**reading, "documentKind": doc_type}  # type: ignore[dict-item]
  return answer


def _now_iso() -> str:
  return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _write(session: AsyncSession, sql: str, params: dict[str, Any], step: str) -> list[dict[str, Any]]:
  """One write in a savepoint, so a refusal leaves the caller's transaction usable; it raises the TS's
  `<step> failed: <message>` for the handler or the sweep to log."""
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise RouteFromArkivError(f"{step} failed: {result.error.orig}")
  return result.rows


async def route_classified_document(
  session: AsyncSession,
  *,
  document_id: str,
  company_id: str,
  user_id: str | None,
  doc_type: str,
  admission: Literal["admitted", "held"],
  decided_by: Literal["model", "human"] | None = None,
) -> RouteOutcome:
  """routeClassifiedDocument: queue, requeue, retype or route the inbox items of a document Arkiv just classified."""
  docs = await _rows(
    session,
    """SELECT id::text AS id, user_id::text AS user_id, journal_entry_id::text AS journal_entry_id, extracted_data, extraction_model, created_at, upload_source,
              file_name, sha256_hash
         FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    {"id": document_id, "c": company_id},
  )
  if not docs:
    return "not_found"
  doc = docs[0]
  items = await _rows(
    session,
    """SELECT id::text AS id, source, channel_context, kind_hint, extracted_data, routed_to_arkiv_at, created_supplier_invoice_id, created_journal_entry_id,
              matched_transaction_id
         FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(:d AS uuid)""",
    {"c": company_id, "d": document_id},
  )

  if doc_type in VOUCHER_TYPES and admission == "admitted":
    if doc["journal_entry_id"] or any(is_inbox_item_taken(i) for i in items):
      return "booked"
    open_item = next((i for i in items if not is_inbox_item_taken(i)), None)
    if open_item is not None:
      # Only a person's type is written on the item: a model's type never overrides the inbox reader.
      answer = persons_answer(doc_type, open_item, doc["extracted_data"]) if decided_by == "human" else None
      if not open_item["routed_to_arkiv_at"] and not answer:
        return "already_queued"
      # Guarded on the open-item predicate: an item booked or matched since it was read keeps what it was booked as.
      sets = ["routed_to_arkiv_at = NULL", "routed_doc_type = NULL"]
      params: dict[str, Any] = {"id": open_item["id"], "c": company_id}
      if answer and "kind_hint" in answer:
        sets.append("kind_hint = :hint")
        params["hint"] = answer["kind_hint"]
      if answer and "extracted_data" in answer:
        sets.append("extracted_data = CAST(:extracted AS jsonb)")
        params["extracted"] = to_json(answer["extracted_data"])
      updated = await _write(
        session,
        f"""UPDATE invoice_inbox_items SET {", ".join(sets)}
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid){WHERE_INBOX_ITEM_FREE}
             RETURNING id""",
        params,
        "inbox item update",
      )
      if not updated:
        return "booked"
      return "requeued" if open_item["routed_to_arkiv_at"] else "retyped"
    created_at = doc.get("created_at")
    if created_at and (dt.datetime.now(dt.UTC) - created_at).total_seconds() * 1000 > QUEUE_NEW_WITHIN_MS:
      return "left"
    # An agent archived it for a verifikat that is already posted and links it next (api.documents.archive_only): the
    # model's type files nothing in Underlag meanwhile. A person's type in Dokument still queues it.
    if decided_by != "human" and is_archive_only_upload(doc):
      return "left"
    # A byte-identical copy of a document that is already booked or already has its place in the queue gets no second
    # item: queueing it is a double-booking risk, and not every upload door dedupes on content.
    if await has_queued_or_booked_twin(session, company_id, doc):
      return "duplicate_of_queued_or_booked"
    # The door the document came through, not 'upload' for all of them: the source column keeps the closest value its
    # CHECK allows, and the canonical door rides beside it in channel_context.
    intake_source = intake_source_from_upload_source(doc["upload_source"], {"file_name": doc["file_name"]}) or "upload"
    extracted = doc["extracted_data"]
    # A credit note is a supplier document (the hint) that credits an invoice: the reading carries what Arkiv says it
    # is, so the inbox offers Kreditera instead of a new payable (#2980).
    reading = {**extracted, "documentKind": "credit_note"} if doc_type == "credit_note" and extracted is not None else extracted
    inserted = await insert_rows(
      session,
      "invoice_inbox_items",
      {
        "company_id": company_id,
        "user_id": user_id or doc["user_id"],
        "status": "received",
        "source": inbox_source_for_intake(intake_source),
        "channel_context": {"intake_source": intake_source},
        "document_id": document_id,
        "kind_hint": _kind_hint_for(doc_type),
        "extracted_data": reading,
        "extraction_skipped": extracted is None,
      },
      returning="id",
    )
    if inserted.error is not None:
      raise RouteFromArkivError(f"inbox item insert failed: {inserted.error.orig}")
    if extracted is None:
      await _fill_if_read_since(session, company_id, document_id)
    return "queued"

  if not arkiv.is_arkiv_section_enabled(company_id):
    return "left"
  waiting = [
    i
    for i in items
    if is_open_inbox_item(i)
    and not inbox_saw_a_bill(i["extracted_data"] if i["extracted_data"] is not None else doc["extracted_data"], doc_type)
    and (decided_by == "human" or not put_in_underlag_by_a_person(i, doc["upload_source"]))
  ]
  if not waiting:
    return "left"
  await _write(
    session,
    "UPDATE invoice_inbox_items SET routed_to_arkiv_at = CAST(CAST(:now AS text) AS timestamptz), routed_doc_type = :t WHERE id = ANY(CAST(:ids AS uuid[]))",
    {"now": _now_iso(), "t": doc_type, "ids": [i["id"] for i in waiting]},
    "inbox item update",
  )
  return "routed_to_arkiv"


async def _fill_if_read_since(session: AsyncSession, company_id: str, document_id: str) -> None:
  """fillIfReadSince: queued unread, the document is usually still being read (the document-extraction reader runs
  beside the classifier and fills the item when its reading lands, carry_reading_to_queued_items). A reading that
  landed between the fetch and the insert found no item to fill, so one look after filing closes that gap: whichever
  finishes second fills the item. Best effort, never the routing's failure: the inbox list shows the document's
  reading either way."""
  # Owned by agent, whose service reads this package's extension.
  from api.agent.service import propose_bank_match_for_inbox_item

  try:
    looked = await attempt(
      session,
      "SELECT extracted_data FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": document_id, "c": company_id},
    )
    reading = looked.rows[0]["extracted_data"] if looked.error is None and looked.rows else None
    if reading is None:
      return

    async def supplier_for() -> str | None:
      async with session.begin_nested():
        return await match_supplier_id(session, company_id, supplier_identity_from(reading.get("supplier")))

    for item_id in await carry_reading_to_queued_items(session, company_id, document_id, reading, supplier_for):
      await propose_bank_match_for_inbox_item(session, company_id, item_id)
  except Exception as err:
    # The reader fills it when it lands, and the list reads the document's reading meanwhile.
    log.debug("look after filing failed", documentId=document_id, error=str(err))


async def route_stale_queue_items(session: AsyncSession) -> int:
  """routeStaleQueueItems, the sweep's catch-up: queue rows whose document Arkiv has since classified as something not
  booked from here leave the queue the way the live route does, for the companies that see the Dokument section."""
  section = arkiv.arkiv_section_rollout()
  if section != "all" and len(section) == 0:
    return 0
  where = ""
  params: dict[str, Any] = {}
  if section != "all":
    where = " AND i.company_id = ANY(CAST(:section AS uuid[]))"
    params["section"] = list(section)
  rows = await _rows(
    session,
    f"""SELECT i.id::text AS id, i.source, i.channel_context, i.extracted_data, d.doc_type, d.admission_state, d.upload_source
          FROM invoice_inbox_items i JOIN document_attachments d ON d.id = i.document_id
         WHERE i.document_id IS NOT NULL{WHERE_INBOX_ITEM_OPEN}{where}
         LIMIT {_BATCH}""",
    params,
  )
  by_type: dict[str, list[str]] = {}
  for r in rows:
    if not r["doc_type"] or r["admission_state"] != "admitted" or r["doc_type"] in VOUCHER_TYPES:
      continue
    if inbox_saw_a_bill(r["extracted_data"], r["doc_type"]):
      continue
    # The catch-up cannot tell who typed the document: a person's own upload is left to the live route, which moves it
    # on a person's type only.
    if put_in_underlag_by_a_person(r, r["upload_source"]):
      continue
    by_type.setdefault(r["doc_type"], []).append(r["id"])
  routed = 0
  now = _now_iso()
  for doc_type, ids in by_type.items():
    await _write(
      session,
      "UPDATE invoice_inbox_items SET routed_to_arkiv_at = CAST(CAST(:now AS text) AS timestamptz), routed_doc_type = :t WHERE id = ANY(CAST(:ids AS uuid[]))",
      {"now": now, "t": doc_type, "ids": ids},
      "stale queue update",
    )
    routed += len(ids)
  return routed


async def requeue_hidden_routed_items(session: AsyncSession) -> int:
  """requeueHiddenRoutedItems: a routed row of a company that does not see the Dokument section comes back to
  Underlag, a bounded batch per pass. Booked rows are cleared too: they show among the booked ones instead of
  nowhere."""
  section = arkiv.arkiv_section_rollout()
  if section == "all":
    return 0
  where = ""
  params: dict[str, Any] = {}
  if len(section) > 0:
    where = " AND NOT (company_id = ANY(CAST(:section AS uuid[])))"
    params["section"] = list(section)
  ids = [
    r["id"] for r in await _rows(session, f"SELECT id::text AS id FROM invoice_inbox_items WHERE routed_to_arkiv_at IS NOT NULL{where} LIMIT {_BATCH}", params)
  ]
  if not ids:
    return 0
  await _write(
    session,
    "UPDATE invoice_inbox_items SET routed_to_arkiv_at = NULL, routed_doc_type = NULL WHERE id = ANY(CAST(:ids AS uuid[]))",
    {"ids": ids},
    "routed item requeue",
  )
  return len(ids)
