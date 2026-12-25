"""Upload, extract and file an invoice-inbox item (port of
src/extensions/general/invoice-inbox/lib/upload-and-extract.ts, ported early by purchasing.api.02 for the upload,
signed-upload and inbound routes; its test files stay purchasing.api.03's).

One pipeline for every channel (upload, e-mail, WhatsApp): archive the bytes (content dedupe, the inbox owns the
extraction), adopt the existing item for a deduplicated document, record DocumentIngested, apply the page-count gate
(long PDFs are sliced to the first pages plus the last), decide the entitlement / sandbox / opt-out / unconfigured
verdict, extract (synchronously, or deferred for the web upload) and insert the inbox row.

Differences from the TS, both forced by the stack:
- pdf-lib is pypdfium2 (already a dependency): page counting and the slice.
- The deferred extraction the TS ran after the response (next/server `after`) is the worker job
  `supplier_invoices.inbox_deferred_extraction`, enqueued after the request commits; the job reads the archived bytes
  back from storage. Outside a JobQueueManager (scripts, tests) it runs in-process before returning, where the TS fell
  back to a microtask. The sweep cron stays the recovery of last resort.
"""

import io
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import pypdfium2 as pdfium
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.ai import config as ai_config
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_row
from api.common.js_error import error_message, js_slice
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.common.observability.redact import iso_string
from api.common.zod import compile_js_regex, js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.documents import repository
from api.documents.extraction_failure import ExtractionFailure
from api.documents.inbox_item_state import WHERE_INBOX_ITEM_FREE, is_inbox_item_taken, item_stage
from api.documents.person_corrections import keep_stored_person_choices
from api.documents.queued_inbox_item import adopt_queued_inbox_item
from api.documents.reading_correction import mirror_corrected_reading_to_document
from api.documents.upload_types import INBOX_UPLOAD_TYPES
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.supplier_invoices.mirror_extraction import mirror_extraction_to_document
from api.supplier_invoices.route_from_arkiv import VOUCHER_TYPES, put_in_underlag_by_a_person, route_classified_document
from api.suppliers.match import match_supplier_id
from api.transactions.inbox_underlag import stamp_new_inbox_item_if_document_linked

log = create_logger("invoice-inbox")

DEFERRED_EXTRACTION_ACTOR = "supplier_invoices.inbox_deferred_extraction"

type Source = Literal["upload", "email", "whatsapp"]

MAX_FILE_SIZE = 10 * 1024 * 1024

# Page budget for auto-extraction: a model that reads PDF bytes natively handles 8 pages; a rasterizing backend gets
# every page as an image in the prompt, so the conservative 3 stays.
MAX_PAGES_FOR_AUTO_EXTRACT = 3
MAX_PAGES_FOR_AUTO_EXTRACT_NATIVE = 8

UPLOAD_ALLOWED_MIME_TYPES = frozenset(INBOX_UPLOAD_TYPES)
# The e-mail pipeline also takes HTML (the mail IS the underlag); never the upload routes.
EMAIL_ALLOWED_MIME_TYPES = UPLOAD_ALLOWED_MIME_TYPES | {"text/html"}

_NOT_WORD = re.compile(r"[^\w.-]", re.ASCII)
_MIME = re.compile(r"^[\w./+-]+\Z", re.ASCII)
_LEADING_WS = compile_js_regex(r"^[\ufeff\s]+")
_CONTROL = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")


def sanitise_filename(raw: str | None, fallback: str) -> str:
  """Defense in depth for names from .eml inner attachments and rejection metadata: the basename, exotic characters
  folded to '_', at most 200 characters."""
  base = os.path.basename(js_trim(str(raw if raw is not None else "")).rstrip("/"))
  # The JS regex has no u flag: it replaces UTF-16 code units, so a character outside the BMP becomes "__".
  cleaned = js_slice("".join(ch if not _NOT_WORD.match(ch) else "_" * (2 if ord(ch) > 0xFFFF else 1) for ch in base), 200)
  return cleaned or fallback


def sanitise_mime(raw: str | None) -> str:
  value = js_slice(js_trim(str(raw if raw is not None else "")), 120)
  return value if _MIME.match(value) else "application/octet-stream"


def max_pages_for_auto_extract() -> int:
  return MAX_PAGES_FOR_AUTO_EXTRACT_NATIVE if ai_config.get_ai_status().capabilities.pdf_native else MAX_PAGES_FOR_AUTO_EXTRACT


def count_pdf_pages(buffer: bytes) -> int | None:
  """The page count, or None when the bytes are not a parseable PDF (treated as "small enough")."""
  try:
    pdf = pdfium.PdfDocument(bytes(buffer))
  except Exception:
    return None
  try:
    return len(pdf)
  finally:
    pdf.close()


def slice_pdf_for_extraction(buffer: bytes, max_pages: int) -> bytes | None:
  """A slim copy for extraction: the first max_pages-1 pages plus the last (totals, OCR and "Att betala" sit on the
  final page). None when slicing fails (encrypted or malformed), so the caller falls back to the skip."""
  try:
    src = pdfium.PdfDocument(bytes(buffer))
    try:
      total = len(src)
      if total > max_pages and max_pages >= 2:
        indices = [*range(max_pages - 1), total - 1]
      else:
        indices = list(range(min(max_pages, total)))
      dst = pdfium.PdfDocument.new()
      try:
        dst.import_pages(src, indices)
        out = io.BytesIO()
        dst.save(out)
        return out.getvalue()
      finally:
        dst.close()
    finally:
      src.close()
  except Exception:
    return None


async def is_sandbox_company(session: AsyncSession, company_id: str) -> bool:
  """Sandbox companies (24h anonymous demo accounts) skip extraction: no model call on a throwaway account."""
  fetched = await repository.fetch(session, "SELECT is_sandbox FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  if fetched.error is not None or fetched.first is None:
    return False
  return fetched.first.get("is_sandbox") is True


def ensure_html_document(html: str) -> bytes:
  """Wrap a mail-body fragment in a minimal document shell unless it already is one: the archive holds self-contained
  files, and the magic-byte check wants a doctype or root element."""
  head = js_slice(_LEADING_WS.sub("", html), 256).lower()
  full_document = head.startswith(("<!doctype html", "<html", "<?xml"))
  full = html if full_document else f'<!doctype html>\n<html>\n<head><meta charset="utf-8"></head>\n<body>\n{html}\n</body>\n</html>\n'
  # TextEncoder: a lone surrogate (a JS string's unpaired half, e.g. from a mail's JSON) is written as U+FFFD.
  return full.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")


def _sanitise_caption(raw: str | None) -> str | None:
  """Chat captions are attacker-adjacent free text: control characters stripped, at most 500 characters."""
  if not raw:
    return None
  cleaned = js_slice(js_trim(_CONTROL.sub("", raw)), 500)
  return cleaned or None


def email_context_of(meta: Mapping[str, Any] | None) -> dict[str, Any]:
  """What the reading gets from the mail, {subject, receivedAt}: its received day and subject settle numeric dates that
  read both ways (crm#1749). The inbox row stores the same two as email_received_at and email_subject, which is where a
  re-reading of the item takes them from."""
  received = (meta or {}).get("receivedAt")
  return {"subject": (meta or {}).get("subject"), "receivedAt": iso_string(received) if isinstance(received, datetime) else received}


async def _find_filed_delivery(session: AsyncSession, company_id: str, meta: dict[str, Any], insert_error: dict[str, Any] | None) -> dict[str, Any] | None:
  """The inbox row another delivery of the same mail attachment already filed. Resend delivers at least once and
  redelivers a webhook that has not answered within its timeout while the first run is still extracting, so two runs can
  both pass the webhook's "already filed?" check and meet at the insert. The (company_id, resend_email_id,
  resend_attachment_id) unique index lets one win; for the other the violation means "already received", not a failure.
  None for any other error, or when no such row is found, so the caller raises the original error."""
  if (insert_error or {}).get("code") != "23505" or not meta.get("resendEmailId") or not meta.get("resendAttachmentId"):
    return None
  filed = await repository.fetch(
    session,
    """
      SELECT id, status, document_id, extracted_data, matched_supplier_id, matched_transaction_id FROM invoice_inbox_items
       WHERE company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id = :a LIMIT 1
    """,
    {"c": company_id, "e": meta["resendEmailId"], "a": meta["resendAttachmentId"]},
  )
  return pg_row(filed.first) if filed.error is None and filed.first is not None else None


def _filed_delivery_result(doc_id: str, item: dict[str, Any]) -> dict[str, Any]:
  return {
    "document_id": item.get("document_id") or doc_id,
    "inbox_item_id": item["id"],
    "status": item["status"],
    "extracted_data": item.get("extracted_data"),
    "matched_supplier_id": item.get("matched_supplier_id"),
    "matched_transaction_id": item.get("matched_transaction_id"),
    "extraction_skipped": True,
    "skip_reason": "duplicate_delivery",
    "page_count": None,
    "duplicate": True,
  }


type DuplicateItemState = Literal["booked", "arkiv", "inbox"]


def duplicate_item_state(item: dict[str, Any]) -> DuplicateItemState:
  """Where an inbox item a duplicate upload was folded into stands: booked (a supplier invoice or a verifikat holds it),
  taken by Arkiv (not underlag, it lives in Dokument) or still in the inbox."""
  if item_stage(item) == "booked":
    return "booked"
  return "arkiv" if item.get("routed_to_arkiv_at") else "inbox"


def _now() -> datetime:
  return datetime.now(UTC)


def _jsonb(value: Any) -> str | None:
  return None if value is None else js_stringify(to_js_value(value))


async def _history(session: AsyncSession, event: AppendEventInput, failure: str) -> None:
  try:
    await append_processing_history_with_session(session, event)
  except Exception as err:
    log.error(failure, {"error": error_message(err)})  # noqa: TRY400 - the TS console.error, no traceback


def _actor(source: Source, user_id: str, actor_id: str | None) -> dict[str, str]:
  if actor_id:
    return {"type": "system", "id": actor_id}
  if source == "email":
    return {"type": "system", "id": "resend-inbound"}
  return {"type": "user", "id": user_id}


def _or_none(value: Any) -> Any:
  """`x || null`."""
  return value if value else None


async def upload_and_extract(
  session: AsyncSession,
  user_id: str,
  company_id: str,
  file: dict[str, Any],
  source: Source,
  email_meta: dict[str, Any] | None = None,
  matched_transaction_id: str | None = None,
  opts: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """`file` is {name, buffer, type}; `email_meta` {from, subject, receivedAt, messageId, bodyText, resendEmailId,
  resendAttachmentId, kindHint}; `opts` {skipExtraction, channelMeta: {whatsappMessageId, caption}, channelContext,
  actorId, deferExtraction}. channelContext is the provenance of a door that is not a chat (a partner delivery): the new
  row's channel_context when channelMeta is absent; an item adopted for duplicate content keeps its own."""
  upload_source = "email" if source == "email" else "whatsapp" if source == "whatsapp" else "file_upload"
  doc = await document_service.upload_document(
    session,
    user_id,
    company_id,
    {"name": file["name"], "buffer": file["buffer"], "type": file["type"]},
    # Every inbox channel dedupes on content; this pipeline extracts and mirrors, the extraction handler yields.
    {"upload_source": upload_source, "dedupeByContent": True, "extractionOwner": "invoice-inbox"},
  )
  return await process_archived_document(session, user_id, company_id, doc, file, source, email_meta, matched_transaction_id, opts)


async def _process_archived_document_inner(
  session: AsyncSession,
  user_id: str,
  company_id: str,
  doc: dict[str, Any],
  file: dict[str, Any],
  source: Source,
  email_meta: dict[str, Any] | None,
  matched_transaction_id: str | None,
  opts: dict[str, Any],
) -> dict[str, Any]:
  correlation_id = str(uuid.uuid4())
  meta = email_meta or {}
  doc_id = str(doc["id"])
  # The archive validated the bytes and resolved their type: history and both extraction paths use it.
  file = {**file, "type": doc.get("mime_type") or file["type"]}

  if doc.get("deduplicated"):
    adopted_rows = await repository.fetch(
      session,
      """
        SELECT id, status, source, channel_context, created_at, extracted_data, matched_supplier_id, matched_transaction_id, kind_hint,
               created_supplier_invoice_id, created_journal_entry_id, routed_to_arkiv_at
          FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(:d AS uuid) ORDER BY created_at ASC LIMIT 1
      """,
      {"c": company_id, "d": doc_id},
    )
    if adopted_rows.error is not None:
      # Fail closed: falling through would file a second item for a document that may already carry one.
      raise RuntimeError(f"Duplicate-item lookup failed: {adopted_rows.error.get('message')}")
    adopted = pg_row(adopted_rows.first) if adopted_rows.first is not None else None
    if adopted is not None:
      # The +lev / +ver tag of a second delivery is the sender's explicit reclassification (#2569): the newer intent
      # wins, but only while the item is unconsumed, and the UPDATE's own guard decides.
      hint_before = adopted.get("kind_hint")
      hint_after = hint_before
      hint_skipped: str | None = None
      incoming = meta.get("kindHint")
      if incoming is not None and incoming != hint_before:
        if is_inbox_item_taken(adopted):
          hint_skipped = "consumed"
        else:
          updated = await repository.fetch(
            session,
            f"""
              UPDATE invoice_inbox_items SET kind_hint = :h
               WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid){WHERE_INBOX_ITEM_FREE}
              RETURNING id
            """,
            {"h": incoming, "id": adopted["id"], "c": company_id},
          )
          if updated.error is not None:
            log.error("[invoice-inbox] Failed to adopt kind hint on duplicate:", updated.error)
            hint_skipped = "write_failed"
          elif not updated.rows:
            hint_skipped = "consumed"
          else:
            hint_after = incoming
      # A person uploading again in Underlag their own upload that Arkiv took wants it handled there (crm#1954): the item
      # comes back, and the routing leaves it (put_in_underlag_by_a_person). Guarded like the hint above: a booking or a
      # match since wins, and the answer stays where the item is.
      requeued = False
      persons_upload = source == "upload" and not opts.get("channelContext") and not opts.get("channelMeta")
      if (
        duplicate_item_state(adopted) == "arkiv"
        and persons_upload
        and put_in_underlag_by_a_person(adopted, doc.get("upload_source"))
        and not is_inbox_item_taken(adopted)
      ):
        brought_back = await repository.fetch(
          session,
          f"""
            UPDATE invoice_inbox_items SET routed_to_arkiv_at = NULL, routed_doc_type = NULL
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid){WHERE_INBOX_ITEM_FREE}
            RETURNING id
          """,
          {"id": adopted["id"], "c": company_id},
        )
        if brought_back.error is not None:
          log.error("[invoice-inbox] Failed to bring a re-uploaded item back to Underlag:", brought_back.error)
        else:
          requeued = len(brought_back.rows) > 0
      state: DuplicateItemState = "inbox" if requeued else duplicate_item_state(adopted)
      await _history(
        session,
        AppendEventInput(
          company_id=company_id,
          correlation_id=correlation_id,
          aggregate_type="Document",
          aggregate_id=doc_id,
          event_type="DocumentDuplicateSkipped",
          payload={
            "channel": source,
            "document_id": doc_id,
            "inbox_item_id": adopted["id"],
            "reason": "duplicate_content",
            "kind_hint_incoming": incoming,
            "kind_hint_before": hint_before,
            "kind_hint_after": hint_after,
            "kind_hint_skipped": hint_skipped,
            "requeued_from_arkiv": requeued,
          },
          actor=_actor(source, user_id, opts.get("actorId")),
          occurred_at=_now(),
        ),
        "[invoice-inbox] Failed to append DocumentDuplicateSkipped:",
      )
      return {
        "document_id": doc_id,
        "inbox_item_id": adopted["id"],
        "status": adopted["status"],
        "extracted_data": adopted.get("extracted_data"),
        "matched_supplier_id": adopted.get("matched_supplier_id"),
        "matched_transaction_id": adopted.get("matched_transaction_id"),
        "extraction_skipped": True,
        "skip_reason": "duplicate_content",
        "page_count": None,
        "duplicate": True,
        # Where the earlier copy is, so the door that received this one can say so instead of promising a new item (PH 225):
        # a booked item never shows in Behöver dig, and one Arkiv took is in Dokument.
        "duplicate_of": {"received_at": adopted.get("created_at"), "state": state},
      }

  await _history(
    session,
    AppendEventInput(
      company_id=company_id,
      correlation_id=correlation_id,
      aggregate_type="Document",
      aggregate_id=doc_id,
      event_type="DocumentIngested",
      payload={"channel": source, "document_id": doc_id, "mime_type": file["type"], "size_bytes": len(file["buffer"])},
      actor=_actor(source, user_id, opts.get("actorId")),
      occurred_at=_now(),
    ),
    "[invoice-inbox] Failed to append DocumentIngested:",
  )

  # Page-count gate (issue #553): PDFs above the budget are sliced before extraction; a malformed PDF is not gated.
  max_pages = max_pages_for_auto_extract()
  page_count = count_pdf_pages(file["buffer"]) if file["type"] == "application/pdf" else None
  gated_by_page_count = page_count is not None and page_count > max_pages
  sandbox = await is_sandbox_company(session, company_id)
  # Paid-tier gate: AI document OCR is the `ai` capability; without it the document is stored with an empty skeleton.
  has_ai = await capabilities.has_capability(session, company_id, CAPABILITY.ai)
  # no-AI-entitlement > sandbox > client opt-out > AI unconfigured: all decidable without touching the PDF.
  sync_skip: str | None = (
    "no_ai_entitlement"
    if not has_ai
    else "sandbox"
    if sandbox
    else "client_opt_out"
    if opts.get("skipExtraction")
    else "ai_unconfigured"
    if not ai_config.get_ai_status().configured
    else None
  )

  channel = opts.get("channelMeta")
  channel_context = {"channel": "whatsapp", "caption": _sanitise_caption(channel.get("caption"))} if channel else opts.get("channelContext")
  raw_email_payload = {"messageId": meta["messageId"], "filename": file["name"]} if meta.get("messageId") else None
  row_values: dict[str, Any] = {
    "company_id": company_id,
    "user_id": user_id,
    "source": source,
    "document_id": doc_id,
    "email_from": _or_none(meta.get("from")),
    "email_subject": _or_none(meta.get("subject")),
    "email_received_at": _or_none(meta.get("receivedAt")),
    "email_body_text": _or_none(meta.get("bodyText")),
    "resend_email_id": _or_none(meta.get("resendEmailId")),
    "resend_attachment_id": _or_none(meta.get("resendAttachmentId")),
    "kind_hint": meta.get("kindHint"),
    "raw_email_payload": _jsonb(raw_email_payload),
    "correlation_id": correlation_id,
    "matched_transaction_id": matched_transaction_id,
    "whatsapp_message_id": (channel or {}).get("whatsappMessageId"),
    "channel_context": _jsonb(channel_context),
  }

  if opts.get("deferExtraction") and sync_skip is None:
    # Staged path: extraction WILL call the model, so the row lands as 'processing' and the response goes; the
    # deferred job (or, after a crash, the sweep cron) flips it to 'received'.
    staged = await _insert_item(
      session, {**row_values, "status": "processing", "extracted_data": None, "extraction_skipped": False, "matched_supplier_id": None}
    )
    if staged.error is not None:
      filed = await _find_filed_delivery(session, company_id, meta, staged.error)
      if filed is not None:
        return _filed_delivery_result(doc_id, filed)
    inbox = _created(staged)
    result = {
      "document_id": doc_id,
      "inbox_item_id": inbox["id"],
      "status": inbox["status"],
      "extracted_data": None,
      "matched_supplier_id": inbox.get("matched_supplier_id"),
      "matched_transaction_id": inbox.get("matched_transaction_id"),
      "extraction_skipped": False,
      "skip_reason": None,
      "page_count": page_count,
    }
    await schedule_deferred_extraction(
      session,
      {
        "itemId": inbox["id"],
        "documentId": doc_id,
        "companyId": company_id,
        "correlationId": correlation_id,
        "fileName": file["name"],
        "fileType": file["type"],
        "storagePath": doc.get("storage_path"),
        "pageCount": page_count,
        "gatedByPageCount": gated_by_page_count,
        "maxAutoExtractPages": max_pages,
        "emailContext": email_context_of(meta),
      },
      file["buffer"],
    )
    return result

  # Long PDFs are sliced only when extraction would actually run.
  sliced = slice_pdf_for_extraction(file["buffer"], max_pages) if gated_by_page_count and sync_skip is None else None
  skip_reason = sync_skip if sync_skip is not None else "too_many_pages" if gated_by_page_count and sliced is None else None
  skip_extraction = skip_reason is not None

  extraction: dict[str, Any] = (
    {"data": empty_result(), "rawText": None, "model": None, "skipped": None}
    if skip_extraction
    else await purchasing.extract_invoice_fields(
      buffer=sliced if sliced is not None else bytes(file["buffer"]),
      mime_type=file["type"],
      file_name=file["name"],
      own_company=await purchasing.fetch_own_company_identity(session, company_id),
      email_context=email_context_of(meta),
    )
  )
  extracted = extraction["data"]
  raw_text = extraction.get("rawText")
  if not skip_extraction and sliced is not None and page_count is not None:
    extracted["pages"] = {"total": page_count, "analyzed": max_pages}

  # Supplier match by org-nr, then VAT number, then case-insensitive name (no AI fuzz).
  matched_supplier_id = await match_supplier_id(session, company_id, extracted.get("supplier") or {})
  # One document, one inbox item (crm#1413): Arkiv classifies the archived document on its own clock and may have queued
  # it while the reading above ran. That item is taken over with this delivery's reading and e-mail fields instead of
  # filing a second one beside it.
  queued = await adopt_queued_inbox_item(
    session,
    company_id,
    doc_id,
    {
      "status": "received",
      "source": source,
      "channel_context": channel_context,
      "extracted_data": extracted,
      "extraction_skipped": skip_extraction,
      "matched_supplier_id": matched_supplier_id,
      "kind_hint": meta.get("kindHint"),
      "matched_transaction_id": matched_transaction_id,
      "email_from": row_values["email_from"],
      "email_subject": row_values["email_subject"],
      "email_received_at": row_values["email_received_at"],
      "email_body_text": row_values["email_body_text"],
      "resend_email_id": row_values["resend_email_id"],
      "resend_attachment_id": row_values["resend_attachment_id"],
      "raw_email_payload": raw_email_payload,
      "correlation_id": correlation_id,
      "whatsapp_message_id": row_values["whatsapp_message_id"],
    },
  )
  if queued is not None:
    inbox: dict[str, Any] = dict(queued)
  else:
    received = await _insert_item(
      session,
      {
        **row_values,
        "status": "received",
        "extracted_data": _jsonb(extracted),
        "extraction_skipped": skip_extraction,
        "matched_supplier_id": matched_supplier_id,
      },
    )
    if received.error is not None:
      filed = await _find_filed_delivery(session, company_id, meta, received.error)
      if filed is not None:
        return _filed_delivery_result(doc_id, filed)
    inbox = _created(received)
  if doc.get("deduplicated"):
    # Filed for a document the company already had (no item on it yet): when a verifikat holds that document, the item is
    # booked at birth instead of waiting in Behöver dig beside a booked underlag.
    await stamp_new_inbox_item_if_document_linked(session, company_id, doc_id)

  await mirror_extraction_to_document(
    session,
    doc_id,
    {
      "data": extracted,
      "rawText": raw_text,
      "model": extraction.get("model"),
      "skipped": skip_reason or extraction.get("skipped"),
      "failure": extraction.get("failure"),
    },
  )
  await _attempted(session, company_id, correlation_id, doc_id, inbox["id"], extracted, raw_text, skip_extraction, skip_reason, page_count)
  # Match on arrival: a bank row that already paid it becomes a proposal on the item, never a booking. Best effort,
  # logged inside.
  await agent_service.propose_bank_match_for_inbox_item(session, company_id, inbox["id"])

  return {
    "document_id": doc_id,
    "inbox_item_id": inbox["id"],
    "status": inbox["status"],
    "extracted_data": extracted,
    "matched_supplier_id": inbox.get("matched_supplier_id"),
    "matched_transaction_id": inbox.get("matched_transaction_id"),
    "extraction_skipped": skip_extraction,
    "skip_reason": skip_reason,
    "page_count": page_count,
  }


_JSONB_COLUMNS = ("extracted_data", "raw_email_payload", "channel_context")


async def _insert_item(session: AsyncSession, values: dict[str, Any]) -> repository.Fetched:
  columns = ", ".join(values)
  params = ", ".join(f"CAST(:{k} AS jsonb)" if k in _JSONB_COLUMNS else f":{k}" for k in values)
  binds = {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in values.items()}
  for key in ("company_id", "user_id", "document_id", "matched_transaction_id", "matched_supplier_id", "whatsapp_message_id"):
    if binds.get(key) is not None:
      binds[key] = uuid.UUID(str(binds[key]))
  if binds.get("email_received_at") is not None and isinstance(binds["email_received_at"], str):
    binds["email_received_at"] = datetime.fromisoformat(binds["email_received_at"].replace("Z", "+00:00"))
  return await repository.fetch(session, f"INSERT INTO invoice_inbox_items ({columns}) VALUES ({params}) RETURNING *", binds)


def _created(inserted: repository.Fetched) -> dict[str, Any]:
  if inserted.error is not None or inserted.first is None:
    raise RuntimeError(f"Failed to create inbox item: {(inserted.error or {}).get('message')}")
  return pg_row(inserted.first)


async def _attempted(
  session: AsyncSession,
  company_id: str,
  correlation_id: str,
  document_id: str,
  item_id: str,
  extracted: dict[str, Any],
  raw_text: str | None,
  skipped: bool,
  skip_reason: str | None,
  page_count: int | None,
) -> None:
  await _history(
    session,
    AppendEventInput(
      company_id=company_id,
      correlation_id=correlation_id,
      aggregate_type="Document",
      aggregate_id=document_id,
      event_type="DocumentExtractionAttempted",
      payload={
        "document_id": document_id,
        "inbox_item_id": item_id,
        "succeeded": raw_text is not None and len(raw_text) > 0,
        "extracted_total": (extracted.get("totals") or {}).get("total"),
        "has_org_number": (extracted.get("supplier") or {}).get("orgNumber") is not None,
        "has_ocr": (extracted.get("invoice") or {}).get("paymentReference") is not None,
        "skipped": skipped,
        "skip_reason": skip_reason,
        "page_count": page_count,
      },
      actor={"type": "system", "id": "invoice-inbox-extract"},
      occurred_at=_now(),
    ),
    "[invoice-inbox] Failed to append DocumentExtractionAttempted:",
  )


# ── Deferred extraction (staged web upload) ──────────────────────────────────────────────────────────────────────


def _after_commit_queue() -> Any:
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except (RuntimeError, LookupError):
    return None


async def schedule_deferred_extraction(session: AsyncSession, job: dict[str, Any], buffer: bytes) -> None:
  """Run the extraction after the response: a worker job flushed after the request commits; outside one, in-process
  now (never raising)."""
  queue = _after_commit_queue()
  if queue is not None:
    queue.enqueue_job(DEFERRED_EXTRACTION_ACTOR, job)
    return
  await run_deferred_extraction(session, job, buffer)


@dataclass(slots=True)
class InboxReading:
  extracted: dict[str, Any]
  raw_text: str | None = None
  model: str | None = None
  extraction_skipped: bool = False
  skip_reason: str | None = None
  # extract_invoice_fields' failure; "error" as well when the reading raised.
  failure: ExtractionFailure | None = None


async def read_for_inbox(session: AsyncSession, job: Mapping[str, Any], buffer: bytes) -> InboxReading:
  """The inbox's reading of one archived document, off the request: the page gate's slice (first pages plus the last),
  then extract_invoice_fields. `job` needs companyId, fileName, fileType, pageCount, gatedByPageCount,
  maxAutoExtractPages and emailContext. Shared by the deferred upload worker and the sweep's provider retry, so a retried
  document is read exactly as its upload was. Never raises: a failed extraction is the empty skeleton, and an unsliceable
  long PDF becomes the too_many_pages skip."""
  reading = InboxReading(extracted=empty_result())
  try:
    sliced = slice_pdf_for_extraction(buffer, job["maxAutoExtractPages"]) if job["gatedByPageCount"] else None
    if job["gatedByPageCount"] and sliced is None:
      reading.extraction_skipped = True
      reading.skip_reason = "too_many_pages"
      return reading
    result = await purchasing.extract_invoice_fields(
      buffer=sliced if sliced is not None else bytes(buffer),
      mime_type=job["fileType"],
      file_name=job["fileName"],
      own_company=await purchasing.fetch_own_company_identity(session, job["companyId"]),
      email_context=job.get("emailContext"),
    )
    reading.extracted = result["data"]
    reading.raw_text = result.get("rawText")
    reading.model = result.get("model")
    reading.failure = result.get("failure")
    if result.get("skipped"):
      # No model call could be made: the empty skeleton and the hint, as for the other skips.
      reading.extraction_skipped = True
      reading.skip_reason = result["skipped"]
    if sliced is not None and job.get("pageCount") is not None:
      reading.extracted["pages"] = {"total": job["pageCount"], "analyzed": job["maxAutoExtractPages"]}
  except Exception as err:
    # The empty skeleton stands, as on the synchronous path: the manual-edit and retry affordances take over.
    log.error("[invoice-inbox] Reading failed:", {"error": error_message(err)})  # noqa: TRY400 - the TS console.error, no traceback
    reading.failure = "error"
  return reading


async def run_deferred_extraction(session: AsyncSession, job: dict[str, Any], buffer: bytes | None = None) -> None:
  """Extract, then CAS-flip the 'processing' row to 'received' (a user retry or the sweep may have claimed it first;
  their result wins). Extraction failures become the empty skeleton, as on the synchronous path. Never raises."""
  try:
    if buffer is None:
      stored = await document_service.download_document_object(job["storagePath"], job["companyId"])
      if stored.error is not None or stored.data is None:
        raise RuntimeError(f"Deferred extraction download failed: {stored.error}")
      buffer = stored.data

    read = await read_for_inbox(session, job, buffer)
    extracted = read.extracted

    matched_supplier_id = await match_supplier_id(session, job["companyId"], extracted.get("supplier") or {})
    # A person may have corrected a field and chosen a purchase category while the row waited; what they decided is final
    # and rides along.
    reading, carried_fields = await keep_stored_person_choices(session, job["itemId"], job["companyId"], extracted)
    claimed = await repository.fetch(
      session,
      """
        UPDATE invoice_inbox_items
           SET status = 'received', extracted_data = CAST(:data AS jsonb), extraction_skipped = :skipped, matched_supplier_id = CAST(:s AS uuid)
         WHERE id = CAST(:id AS uuid) AND status = 'processing'
        RETURNING id
      """,
      {"data": _jsonb(reading), "skipped": read.extraction_skipped, "s": matched_supplier_id, "id": job["itemId"]},
    )
    if claimed.error is not None:
      log.error("[invoice-inbox] Deferred extraction flip failed:", claimed.error)
      return
    if not claimed.rows:
      return

    await mirror_extraction_to_document(
      session,
      job["documentId"],
      {"data": extracted, "rawText": read.raw_text, "model": read.model, "skipped": read.skip_reason, "failure": read.failure},
    )
    # The document holds the model's reading now; a person's carried corrections follow it there, as after an edit.
    if carried_fields:
      await mirror_corrected_reading_to_document(session, document_id=job["documentId"], company_id=job["companyId"], reading=reading)
    await _attempted(
      session,
      job["companyId"],
      job["correlationId"],
      job["documentId"],
      job["itemId"],
      extracted,
      read.raw_text,
      read.extraction_skipped,
      read.skip_reason,
      job.get("pageCount"),
    )
    # Match on arrival, now that the item has its reading.
    await agent_service.propose_bank_match_for_inbox_item(session, job["companyId"], job["itemId"])
  except Exception as err:
    log.error("[invoice-inbox] Deferred extraction worker crashed:", {"error": error_message(err)})  # noqa: TRY400 - the TS console.error, no traceback
    # Best-effort flip so the row does not sit in 'processing' until the sweep.
    try:
      await repository.fetch(
        session,
        """
          UPDATE invoice_inbox_items SET status = 'received', extracted_data = CAST(:data AS jsonb), extraction_skipped = false
           WHERE id = CAST(:id AS uuid) AND status = 'processing'
        """,
        {"data": _jsonb(empty_result()), "id": job["itemId"]},
      )
      await mirror_extraction_to_document(session, job["documentId"], {"data": None, "rawText": None})
    except Exception:
      pass


async def process_archived_document(
  session: AsyncSession,
  user_id: str,
  company_id: str,
  doc: dict[str, Any],
  file: dict[str, Any],
  source: Source,
  email_meta: dict[str, Any] | None = None,
  matched_transaction_id: str | None = None,
  opts: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """The inbox row for an archived document, then the routing Arkiv would do: a deduplicated document is already
  classified, so no classification event will come; one Arkiv knows is not booked from here leaves the queue now."""
  result = await _process_archived_document_inner(session, str(user_id), str(company_id), doc, file, source, email_meta, matched_transaction_id, opts or {})
  if doc.get("deduplicated"):
    known = (
      await repository.fetch(session, "SELECT doc_type, admission_state FROM document_attachments WHERE id = CAST(:id AS uuid)", {"id": str(doc["id"])})
    ).first
    if known is not None and known.get("doc_type") and known["doc_type"] not in VOUCHER_TYPES:
      try:
        await route_classified_document(
          session, document_id=str(doc["id"]), company_id=str(company_id), user_id=str(user_id), doc_type=known["doc_type"], admission=known["admission_state"]
        )
      except Exception as err:
        log.error("[invoice-inbox] routing a deduplicated document failed:", {"error": error_message(err)})  # noqa: TRY400 - the TS console.error, no traceback
  return result
