"""What a user can do to an invoice-inbox item (invoice_inbox_items, the Underlag inbox) (port of
src/lib/documents/inbox-item-actions.ts): list and read items, correct the reading's fields, release a transaction
match, and discard an item. One implementation behind the invoice-inbox extension routes
(/extensions/ext/invoice-inbox/items/**) and the v1 operations (lib/operations/inbox-items.ts), so every door applies
the same rules:

  - an item converted to a supplier invoice is frozen: its reading cannot be edited and it cannot be deleted;
  - a booked item (created_journal_entry_id) cannot be deleted;
  - field edits merge into the reading (never drop fields the edit did not name) under optimistic concurrency on
    updated_at;
  - releasing a transaction match clears the transaction's document pin only when it is still this item's document.

Personal data: lists carry a summary of the reading (vendor, total, dates), never the e-mail body or the full
extracted_data; a single item's read carries both, as the dashboard's detail rail does.

A dry run reads and checks; it writes nothing. Outcomes are the TS OperationOutcome objects as dicts (see
api.documents.document_actions); each statement runs through `repository.fetch` (a savepoint).
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, Literal, TypedDict

from api.agent import service as agent
from api.common.invariants.uuid import is_uuid
from api.common.js_error import truthy
from api.common.js_json import js_stringify, to_js_value
from api.common.pdf.number_text import js_date_parse_ms
from api.common.zod import OMIT, ZMoney, ZodModel, ZString, max_len, refine, regex, trim
from api.documents import repository
from api.documents import service as documents_service
from api.documents.document_actions import cursor_row, keyset_before
from api.documents.inbox_bank_match import read_inbox_bank_match
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, WHERE_INBOX_ITEM_OPEN, is_open_inbox_item, removal_can_be_put_back, with_document_hold
from api.documents.inbox_kind import InboxDocumentKind
from api.documents.intake_sources import intake_source_for_inbox_item
from api.documents.operation_context import OperationContext
from api.documents.person_corrections import correction_paths, with_person_fields
from api.public_v1 import service as public_v1
from api.supplier_invoices.inbox_purchase_category import resolve_inbox_purchase_categories
from api.transactions import service as transactions

type Outcome = dict[str, Any]

NOT_FOUND: Outcome = {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}


def failed(error: Any) -> Outcome:
  return {"ok": False, "code": "UNKNOWN_ERROR", "error": error}


# Per-item underlag verdict (#1548), or 'unknown' when the document row could not be read.
type UnderlagStatus = Literal["anchored", "unlinked", "unlinked_locked", "anchored_elsewhere", "unknown"]

# ── Read ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_SUMMARY_COLUMNS = ", ".join(
  [
    "id", "status", "source", "created_at", "document_id", "extracted_data", "matched_supplier_id", "matched_transaction_id",
    "created_supplier_invoice_id", "created_journal_entry_id", "routed_to_arkiv_at", "email_from", "email_subject", "email_received_at",
    "error_message", "kind_hint",
  ]
)  # fmt: skip


def _object(v: Any) -> dict[str, Any] | None:
  return v if isinstance(v, dict) else None


def reading_summary(extracted: Any) -> dict[str, Any]:
  """What a list says about a reading: the vendor, the total, its currency and the invoice date. `extracted?.supplier`
  and friends: a jsonb reading that is not an object (an array, a string, a number) has none
  of these keys, so the summary fields come back null rather than failing the whole page."""
  reading = _object(extracted) or {}
  supplier = _object(reading.get("supplier"))
  invoice = _object(reading.get("invoice"))
  totals = _object(reading.get("totals"))
  name = supplier.get("name") if supplier else None
  total = totals.get("total") if totals else None
  currency = invoice.get("currency") if invoice else None
  invoice_date = invoice.get("invoiceDate") if invoice else None
  return {
    "vendor_name": name if isinstance(name, str) and name else None,
    "amount": total if isinstance(total, int | float) and not isinstance(total, bool) else None,
    "currency": currency if isinstance(currency, str) and currency else None,
    "invoice_date": invoice_date if isinstance(invoice_date, str) and invoice_date else None,
  }


class InboxBookedState(TypedDict):
  # The verifikat that books the item's matched transaction, when it is booked.
  journal_entry_id: str | None
  # Whether THIS item's document reached that verifikat; None when nothing to judge.
  underlag: UnderlagStatus | None


async def resolve_inbox_booked_state(session: Any, company_id: Any, rows: Sequence[dict[str, Any]]) -> dict[str, InboxBookedState]:
  """The booked-state enrichment every inbox list and detail applies (the dashboard routes and the v1 operations): a
  matched but unstamped item whose transaction is booked reports that verifikat, and whether THIS item's document
  actually reached it (#1548).

  created_journal_entry_id is UNIQUE per verifikat, so on a samlingsverifikat only one of N items can carry it:
  deriving "booked" from the transaction's own state is what lets the rest leave the active inbox. The transaction
  being booked says a verifikat exists, not that this item's underlag reached it, so a document whose link failed or
  that is anchored to another verifikat keeps the item in "Att göra". Absent from the anchoring read means the document
  row could not be read: 'unknown', which the UI treats like a divergent item. Never booked on a guess. `rows` carry
  id, document_id, matched_transaction_id, created_journal_entry_id and created_supplier_invoice_id."""
  out: dict[str, InboxBookedState] = {}
  unresolved = [r for r in rows if r.get("matched_transaction_id") and not r.get("created_journal_entry_id") and not r.get("created_supplier_invoice_id")]
  tx_ids = list(dict.fromkeys(str(r["matched_transaction_id"]) for r in unresolved))
  booked_by_tx = await transactions.resolve_booked_journal_entry_ids(session, company_id, tx_ids) if tx_ids else {}
  to_anchor = [
    {"id": str(r["id"]), "document_id": r.get("document_id"), "journalEntryId": booked_by_tx[str(r["matched_transaction_id"])]}
    for r in unresolved
    if str(r["matched_transaction_id"]) in booked_by_tx
  ]
  anchoring = await transactions.resolve_underlag_anchoring(session, company_id, to_anchor) if to_anchor else {}
  for r in rows:
    derived = booked_by_tx.get(str(r["matched_transaction_id"])) if r.get("matched_transaction_id") else None
    # Only unstamped items were sent to the anchoring read; a stamped sibling is booked by its own column and gets no
    # verdict here.
    unstamped = not r.get("created_journal_entry_id") and not r.get("created_supplier_invoice_id")
    anchored = anchoring.get(str(r["id"]))
    out[str(r["id"])] = {
      "journal_entry_id": derived,
      "underlag": (anchored["status"] if anchored is not None else "unknown") if derived and unstamped else None,
    }
  return out


def to_summary(row: dict[str, Any], extra: InboxBookedState | None) -> dict[str, Any]:
  """InboxItemSummary."""
  return {
    "inbox_item_id": row["id"],
    "status": row["status"],
    "source": row["source"],
    "created_at": row["created_at"],
    "document_id": row.get("document_id"),
    "kind_hint": row.get("kind_hint"),
    **reading_summary(row.get("extracted_data")),
    # Unprocessed = open, the one reading (api.documents.inbox_item_state).
    "processed": not is_open_inbox_item(row),
    "matched_supplier_id": row.get("matched_supplier_id"),
    "matched_transaction_id": row.get("matched_transaction_id"),
    "matched_transaction_journal_entry_id": extra["journal_entry_id"] if extra is not None else None,
    "created_supplier_invoice_id": row.get("created_supplier_invoice_id"),
    "created_journal_entry_id": row.get("created_journal_entry_id"),
    "underlag_status": extra["underlag"] if extra is not None else None,
    "email_from": row.get("email_from"),
    "email_subject": row.get("email_subject"),
    "email_received_at": row.get("email_received_at"),
    "error_message": row.get("error_message"),
  }


class ListInboxItemsFilters(TypedDict, total=False):
  status: Literal["received", "error"]
  unprocessed_only: Literal["true", "false"]
  cursor: str
  limit: int


async def list_inbox_items_page(ctx: OperationContext, filters: ListInboxItemsFilters) -> Outcome:
  """One page of inbox items, newest first, keyset on (created_at, id) descending. unprocessed_only keeps the open
  items: its filter reads the item's own columns and a page then drops the items a verifikat holds the document of, so
  a page can run short with a next_cursor to go on from. A cursor that does not decode starts over."""
  limit = filters.get("limit")
  limit = 50 if limit is None else limit
  decoded = public_v1.decode_default_cursor(filters.get("cursor"))
  params: dict[str, Any] = {"c": ctx.company_id, "n": limit + 1}
  where = "company_id = :c"
  if filters.get("status"):
    where += " AND status = :status"
    params["status"] = filters["status"]
  open_only = filters.get("unprocessed_only") == "true"
  if open_only:
    where += WHERE_INBOX_ITEM_OPEN
  where += keyset_before(decoded, params)
  fetched = await repository.fetch(
    ctx.session,
    f"SELECT {_SUMMARY_COLUMNS}, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :n",
    params,
  )
  if fetched.error is not None:
    return failed(fetched.error)
  rows = [with_document_hold(r) for r in fetched.rows]
  page = rows[:limit]
  last = page[-1] if page else None
  listed = [r for r in page if is_open_inbox_item(r)] if open_only else page
  extras = await resolve_inbox_booked_state(ctx.session, ctx.company_id, listed)
  return {
    "ok": True,
    "data": {
      "inbox_items": [to_summary(row, extras.get(str(row["id"]))) for row in listed],
      "next_cursor": public_v1.encode_default_cursor(cursor_row(last)) if len(rows) > limit and last is not None else None,
    },
  }


# The loader of the one reading (lib/documents/reading/load.ts DocumentReadingLoader, documents.api.05): `(session,
# company_id, {item: the item row as stored})` to the reading. The inbox block's, passed in by the caller: the ledger
# may not import it.
type DocumentReadingLoader = Callable[[Any, Any, dict[str, Any]], Awaitable[dict[str, Any]]]


async def get_inbox_item(ctx: OperationContext, inbox_item_id: str, *, reading: DocumentReadingLoader | None = None) -> Outcome:
  """One item with its full reading and e-mail text. When the item has no reading of its own the document's stands
  in, as on the dashboard (a receipt routed from Dokument before its reading landed). With `reading`, the one reading
  of the item is answered too."""
  if not is_uuid(inbox_item_id):
    return NOT_FOUND
  fetched = await repository.fetch(
    ctx.session,
    f"""
      SELECT id, status, source, created_at, updated_at, document_id, extracted_data, extraction_skipped, matched_supplier_id, matched_transaction_id,
             created_supplier_invoice_id, created_journal_entry_id, email_from, email_subject, email_received_at, email_body_text, error_message,
             kind_hint, channel_context, routed_to_arkiv_at, bank_match_transaction_id, bank_match_basis, bank_match_evidence_level,
             bank_match_source_key, {INBOX_ITEM_DOCUMENT_HOLD}
      FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = :c
    """,
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return failed(fetched.error)
  if fetched.first is None:
    return NOT_FOUND
  row = with_document_hold(fetched.first)
  # As stored, before the document's reading stands in below: the reading tells the two apart itself.
  stored_item = dict(row)
  # The proposal is read from the row as stored too: it is a hint, so a failed read answers none.
  bank_match = None
  try:
    bank_match = await read_inbox_bank_match(ctx.session, ctx.company_id, dict(row))
  except Exception as err:
    ctx.log.warn("inbox item bank match read failed", {"inboxItemId": inbox_item_id, "reason": str(err)})

  file_name = None
  upload_source = None
  if row.get("document_id"):
    doc = await repository.fetch(
      ctx.session,
      "SELECT id, file_name, extracted_data, upload_source FROM document_attachments WHERE id = :id AND company_id = :c",
      {"id": row["document_id"], "c": ctx.company_id},
    )
    if doc.error is not None:
      return failed(doc.error)
    document = doc.first
    file_name = document.get("file_name") if document is not None else None
    upload_source = document.get("upload_source") if document is not None else None
    # `document?.extracted_data` is JS truthiness: an empty object or array still stands in; 0, '' and false do not.
    if row.get("extracted_data") is None and document is not None and truthy(document.get("extracted_data")):
      row["extracted_data"] = document["extracted_data"]
      row["extraction_skipped"] = False

  the_reading = None
  if reading is not None:
    try:
      the_reading = await reading(ctx.session, ctx.company_id, {"item": stored_item})
    except Exception as err:
      return failed(err)

  extras = await resolve_inbox_booked_state(ctx.session, ctx.company_id, [row])
  purchase_categories = await resolve_inbox_purchase_categories(ctx.session, ctx.company_id, [row])
  return {
    "ok": True,
    "data": {
      **to_summary(row, extras.get(str(row["id"]))),
      "extracted_data": row.get("extracted_data"),
      "purchase_category": purchase_categories.get(str(row["id"])),
      "extraction_skipped": row.get("extraction_skipped") is True,
      "email_body_text": row.get("email_body_text"),
      "file_name": file_name,
      "updated_at": row["updated_at"],
      "intake_source": intake_source_for_inbox_item(
        {
          "source": row.get("source"),
          "channel_context": row.get("channel_context"),
          "document_upload_source": upload_source,
          "document_file_name": file_name,
        }
      ),
      **({"reading": the_reading} if the_reading is not None else {}),
      "bank_match": bank_match,
    },
  }


# ── Delete ───────────────────────────────────────────────────────────────────────────────────────────────────────


async def delete_preview(ctx: OperationContext, item: dict[str, Any]) -> dict[str, Any]:
  """What approving a delete removes, and how the approver recognises the item (crm#1411, crm#1412): the item goes,
  the document stays in the archive, and the preview says both outright, with the file name, supplier, amount and
  sender to tell one item from another. A file name that cannot be read is left out, never a reason to refuse.

  can_be_put_back is removal_can_be_put_back on the row and on the verifikat that holds its document: the approval
  sentence of a staged removal promises Senast borttagna only when it is true. A document that cannot be read answers
  False: nothing is promised on a guess."""
  file_name = None
  can_be_put_back = False
  if item.get("document_id"):
    fetched = await repository.fetch(
      ctx.session,
      """
        SELECT d.file_name, d.journal_entry_id,
          CASE WHEN e.id IS NULL THEN NULL ELSE jsonb_build_object('status', e.status) END AS entry
        FROM document_attachments d
        LEFT JOIN journal_entries e ON e.id = d.journal_entry_id
        WHERE d.id = CAST(CAST(:d AS text) AS uuid) AND d.company_id = :c
      """,
      {"d": str(item["document_id"]), "c": ctx.company_id},
    )
    document = fetched.first
    file_name = document.get("file_name") if document else None
    can_be_put_back = document is not None and removal_can_be_put_back(
      with_document_hold({**item, "document_hold": {"journal_entry_id": document.get("journal_entry_id"), "entry": document.get("entry")}})
    )
  reading = reading_summary(item.get("extracted_data"))
  return {
    "inbox_item_id": item["id"],
    "document_id": item.get("document_id"),
    "inbox_item_deleted": True,
    "document_kept": True,
    "can_be_put_back": can_be_put_back,
    "file_name": file_name,
    "supplier_name": reading["vendor_name"],
    "amount": reading["amount"],
    "currency": reading["currency"],
    "invoice_date": reading["invoice_date"],
    "email_from": item.get("email_from"),
    "email_subject": item.get("email_subject"),
    "received_at": item.get("created_at"),
  }


async def delete_inbox_item(ctx: OperationContext, inbox_item_id: str, *, dry_run: bool = False) -> Outcome:
  """Discard an inbox item. Refused once it became a supplier invoice or was booked. The document it carried stays in
  the archive (a separate row with its own deletion rule), and the decision row keeps the item as it was, so it can be
  put back (restoreInboxItem, lib/operations/inbox-restore.ts). An item without a document leaves no decision row and
  cannot be put back; whether a removal can be undone is removal_can_be_put_back (api.documents.inbox_item_state), and
  the dry run answers it as can_be_put_back."""
  fetched = await repository.fetch(
    ctx.session,
    # The whole row: the decision keeps it as it was deleted.
    "SELECT * FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  item = fetched.first
  # A failed read answers 404, as the dashboard route always has.
  if fetched.error is not None or item is None:
    return NOT_FOUND
  if item.get("created_supplier_invoice_id"):
    return {"ok": False, "code": "INBOX_ITEM_DELETE_CONVERTED", "details": {"supplier_invoice_id": item["created_supplier_invoice_id"]}}
  if item.get("created_journal_entry_id"):
    return {"ok": False, "code": "INBOX_ITEM_DELETE_BOOKED", "details": {"journal_entry_id": item["created_journal_entry_id"]}}

  if dry_run:
    return {"ok": True, "dryRun": True, "preview": await delete_preview(ctx, item)}

  # Deleting the item dismisses the model's reading of its underlag.
  extraction_snapshot = await agent.snapshot_inbox_extraction(ctx.session, ctx.company_id, item)

  deleted = await repository.fetch(
    ctx.session, "DELETE FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": inbox_item_id, "c": ctx.company_id}
  )
  if deleted.error is not None:
    return failed(deleted.error)
  # Deleting ran one guard: the item was neither converted nor booked.
  await agent.record_inbox_decision(ctx.session, extraction_snapshot, None, ctx.user_id, [agent.passed("already_booked")], item)
  return {"ok": True, "data": {"id": inbox_item_id, "deleted": True}}


class InboxItemRemoval(TypedDict, total=False):
  """What became of one item of a batch: gone (`removed` true), or refused with the code the single delete answers."""

  id: str
  removed: bool
  code: str


async def delete_inbox_items(ctx: OperationContext, inbox_item_ids: Sequence[str]) -> list[InboxItemRemoval]:
  """Discard several inbox items, one at a time through delete_inbox_item, so each item meets the same rules as a
  single delete (converted or booked: refused) and leaves the same decision row. One refusal or failure never stops
  the rest: every id gets its own outcome, in the order asked (an id named twice is taken once)."""
  results: list[InboxItemRemoval] = []
  for id_ in dict.fromkeys(inbox_item_ids):
    try:
      outcome = await delete_inbox_item(ctx, id_)
      if outcome["ok"]:
        results.append({"id": id_, "removed": True})
        continue
      if outcome.get("error"):
        ctx.log.error("inbox item removal failed", outcome["error"], {"inbox_item_id": id_, "code": outcome["code"]})
      results.append({"id": id_, "removed": False, "code": outcome["code"]})
    except Exception as error:
      ctx.log.error("inbox item removal threw", error, {"inbox_item_id": id_})  # noqa: TRY400 - console.error, as the TS logged it
      results.append({"id": id_, "removed": False, "code": "UNKNOWN_ERROR"})
  return results


# ── Release a transaction match ─────────────────────────────────────────────────────────────────────────────────


async def unmatch_inbox_item_transaction(ctx: OperationContext, inbox_item_id: str, *, dry_run: bool = False) -> Outcome:
  """Clear the item's transaction match (a wrong pairing, or to pair it again). The transaction's document pin is
  cleared too, but only while it is still this item's document: a document from another source stays."""
  fetched = await repository.fetch(
    ctx.session,
    "SELECT id, document_id, matched_transaction_id FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  existing = fetched.first
  if fetched.error is not None or existing is None:
    return NOT_FOUND

  released_transaction_id = existing.get("matched_transaction_id")

  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "inbox_item_id": existing["id"],
        "released_transaction_id": released_transaction_id,
        "clears_transaction_document": released_transaction_id is not None and existing.get("document_id") is not None,
      },
    }

  updated = await repository.fetch(
    ctx.session,
    "UPDATE invoice_inbox_items SET matched_transaction_id = NULL WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  if updated.error is not None:
    return failed(updated.error)

  # Mirror the release onto the transaction's pin, only when it still points at this item's document (never a
  # document from another source). Best-effort: the item's own match is the primary effect.
  if released_transaction_id and existing.get("document_id"):
    tx_updated = await repository.fetch(
      ctx.session,
      "UPDATE transactions SET document_id = NULL WHERE id = :tx AND company_id = :c AND document_id = :d",
      {"tx": released_transaction_id, "c": ctx.company_id, "d": existing["document_id"]},
    )
    if tx_updated.error is not None:
      ctx.log.error("inbox unmatch: clearing the transaction document pin failed", tx_updated.error)

  return {"ok": True, "data": {"id": inbox_item_id, "matched_transaction_id": None, "released_transaction_id": released_transaction_id}}


# ── Correct the reading's fields ────────────────────────────────────────────────────────────────────────────────

type _NullableString = Annotated[ZString, trim(), max_len(500)] | None
type _NullableDate = (
  Annotated[
    ZString,
    regex(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$", "Invalid date: expected YYYY-MM-DD"),
    # Catch impossible calendar dates like 2026-02-30 that pass the regex (as far as Date.parse refuses them).
    refine(lambda v: js_date_parse_ms(v) is not None, "Invalid calendar date"),
  ]
  | None
)
type _NullableNumber = ZMoney | None


class _SupplierFields(ZodModel):
  name: _NullableString = OMIT
  orgNumber: _NullableString = OMIT
  vatNumber: _NullableString = OMIT
  address: _NullableString = OMIT
  bankgiro: _NullableString = OMIT
  plusgiro: _NullableString = OMIT


class _InvoiceFields(ZodModel):
  invoiceNumber: _NullableString = OMIT
  invoiceDate: _NullableDate = OMIT
  dueDate: _NullableDate = OMIT
  paymentReference: _NullableString = OMIT
  # On a credit note: the invoice number it credits (issue #2980).
  creditedInvoiceNumber: _NullableString = OMIT
  # ISO 4217: a loose string would flow into the supplier invoice and produce a faktura with an invalid currency
  # (ML 17 kap 24 § p.9).
  currency: Annotated[ZString, regex(r"^[A-Z]{3}$", "Currency must be a 3-letter ISO 4217 code")] = OMIT


class _TotalsFields(ZodModel):
  subtotal: _NullableNumber = OMIT
  vatAmount: _NullableNumber = OMIT
  total: _NullableNumber = OMIT


class UpdateInboxItemFieldsSchema(ZodModel):
  """The scalar fields a person corrects by hand. Line items and the VAT breakdown stay with the reading and survive
  the merge."""

  # What the document is, as a person decides it: a reading that took a normal invoice for a credit note (or the
  # reverse) is corrected here. Negative totals still read as a credit note until they are corrected.
  documentKind: InboxDocumentKind | None = None
  supplier: _SupplierFields = OMIT
  invoice: _InvoiceFields = OMIT
  totals: _TotalsFields = OMIT


def _spread(v: Any) -> dict[str, Any]:
  """`{...v}`: an object's own keys; an array's or a string's indices (a string per UTF-16 code unit); null,
  undefined, numbers and booleans add nothing."""
  if isinstance(v, dict):
    return dict(v)
  if isinstance(v, list):
    return {str(i): x for i, x in enumerate(v)}
  if isinstance(v, str):
    units = v.encode("utf-16-le", "surrogatepass")
    return {str(i): units[2 * i : 2 * i + 2].decode("utf-16-le", "surrogatepass") for i in range(len(units) // 2)}
  return {}


def _prop(v: Any, key: str) -> Any:
  """`v.key` for a jsonb reading: only an object has the reading's named keys (an array or a string answers undefined)."""
  return v.get(key) if isinstance(v, dict) else None


def merge_inbox_item_fields(current: Any, body: dict[str, Any]) -> dict[str, Any]:
  """Merge a correction (the schema's parse output: only the keys the request named) into the item's reading. The
  spread of the current reading comes first on purpose: naming surviving keys one by one once wiped documentKind,
  merchantCategory, legibility and more on the first manual edit. A hand-set TOTALT stops being a promoted prominent
  amount and is the amount due (no prepaid deduction). The paths the correction names are recorded beside the reading
  (personFields, api.documents.person_corrections), so a new reading never overwrites them."""
  line_items, vat_breakdown, confidence = _prop(current, "lineItems"), _prop(current, "vatBreakdown"), _prop(current, "confidence")
  merged = {
    **_spread(current),
    "supplier": {**_spread(_prop(current, "supplier")), **_spread(body.get("supplier"))},
    "invoice": {**_spread(_prop(current, "invoice")), **_spread(body.get("invoice"))},
    "totals": {**_spread(_prop(current, "totals")), **_spread(body.get("totals"))},
    "lineItems": line_items if line_items is not None else [],
    "vatBreakdown": vat_breakdown if vat_breakdown is not None else [],
    "confidence": confidence if confidence is not None else 0,
  }
  if isinstance(body.get("totals"), dict) and "total" in body["totals"]:
    merged["totalSource"] = None
    # The amount a person types is the amount due ("Att betala"): it drops a read prepaid deduction (crm#1518).
    if merged["totals"].get("prepaidAmount") is not None:
      merged["totals"] = {**merged["totals"], "prepaidAmount": None}
  if "documentKind" in body:
    merged["documentKind"] = body["documentKind"]
  return with_person_fields(merged, correction_paths(body))


async def update_inbox_item_fields(ctx: OperationContext, inbox_item_id: str, body: dict[str, Any], *, dry_run: bool = False) -> Outcome:
  """Apply a field correction (`body`: UpdateInboxItemFieldsSchema's parse output). Optimistic concurrency on the
  trigger-maintained updated_at: the write is read-merge-write over the whole jsonb, so a racing save must not restore
  its stale copy of every field; zero rows updated answers INBOX_ITEM_EDIT_CONFLICT and the caller re-reads.

  The corrected reading is then mirrored onto the document's extracted_data (mirror_corrected_reading_to_document),
  best effort: a document in a locked period, or a failed write, is logged and the edit still stands."""
  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, document_id, extracted_data, created_supplier_invoice_id, updated_at
      FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {"id": inbox_item_id, "c": ctx.company_id},
  )
  item = fetched.first
  if fetched.error is not None or item is None:
    return NOT_FOUND
  if item.get("created_supplier_invoice_id"):
    return {"ok": False, "code": "INBOX_ITEM_EDIT_LOCKED", "details": {"supplier_invoice_id": item["created_supplier_invoice_id"]}}

  # `(item.extracted_data ?? {})`, spread as JS does: a non-object reading contributes its indices or nothing.
  merged = merge_inbox_item_fields(item.get("extracted_data"), body)

  if dry_run:
    return {"ok": True, "dryRun": True, "preview": {"inbox_item_id": item["id"], "extracted_data": merged}}

  # The updated_at read above goes back as the driver handed it (full precision), so an unchanged row matches.
  updated = await repository.fetch(
    ctx.session,
    """
      UPDATE invoice_inbox_items SET extracted_data = CAST(:data AS jsonb)
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND updated_at = :updated_at
      RETURNING id, extracted_data
    """,
    {"data": js_stringify(to_js_value(merged)), "id": inbox_item_id, "c": ctx.company_id, "updated_at": item["updated_at"]},
  )
  if updated.error is not None:
    return failed(updated.error)
  row = updated.first
  if row is None:
    return {"ok": False, "code": "INBOX_ITEM_EDIT_CONFLICT"}
  await documents_service.mirror_corrected_reading_to_document(
    ctx.session, document_id=item.get("document_id"), company_id=ctx.company_id, reading=row["extracted_data"]
  )
  return {"ok": True, "data": {"id": row["id"], "extracted_data": row["extracted_data"]}}
