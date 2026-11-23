"""Upload, extract and file an invoice-inbox item (port of
src/extensions/general/invoice-inbox/lib/upload-and-extract.ts, ported early by purchasing.api.02 for the upload,
signed-upload, attach and inbound routes; its test files stay purchasing.api.03's).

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
from datetime import UTC, datetime
from typing import Any, Literal

import pypdfium2 as pdfium
from sqlalchemy.ext.asyncio import AsyncSession

from api.ai import config as ai_config
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_row
from api.common.js_error import error_message, js_slice
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.common.zod import compile_js_regex, js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.documents import repository
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.supplier_invoices.mirror_extraction import mirror_extraction_to_document
from api.supplier_invoices.route_from_arkiv import VOUCHER_TYPES, route_classified_document
from api.suppliers.match import match_supplier_id

log = create_logger("invoice-inbox")

DEFERRED_EXTRACTION_ACTOR = "supplier_invoices.inbox_deferred_extraction"

type Source = Literal["upload", "email", "whatsapp"]

MAX_FILE_SIZE = 10 * 1024 * 1024

# Page budget for auto-extraction: a model that reads PDF bytes natively handles 8 pages; a rasterizing backend gets
# every page as an image in the prompt, so the conservative 3 stays.
MAX_PAGES_FOR_AUTO_EXTRACT = 3
MAX_PAGES_FOR_AUTO_EXTRACT_NATIVE = 8

UPLOAD_ALLOWED_MIME_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png", "image/heic", "image/heif", "image/webp"})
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
  resendAttachmentId, kindHint}; `opts` {skipExtraction, channelMeta: {whatsappMessageId, caption}, actorId,
  deferExtraction}."""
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
        SELECT id, status, extracted_data, matched_supplier_id, matched_transaction_id, kind_hint, created_supplier_invoice_id, created_journal_entry_id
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
      still_open = (
        adopted.get("created_supplier_invoice_id") is None and adopted.get("created_journal_entry_id") is None and adopted.get("matched_transaction_id") is None
      )
      if incoming is not None and incoming != hint_before:
        if not still_open:
          hint_skipped = "consumed"
        else:
          updated = await repository.fetch(
            session,
            """
              UPDATE invoice_inbox_items SET kind_hint = :h
               WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
                 AND created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL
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
    "raw_email_payload": _jsonb({"messageId": meta["messageId"], "filename": file["name"]}) if meta.get("messageId") else None,
    "correlation_id": correlation_id,
    "matched_transaction_id": matched_transaction_id,
    "whatsapp_message_id": (channel or {}).get("whatsappMessageId"),
    "channel_context": _jsonb({"channel": "whatsapp", "caption": _sanitise_caption(channel.get("caption"))}) if channel else None,
  }

  if opts.get("deferExtraction") and sync_skip is None:
    # Staged path: extraction WILL call the model, so the row lands as 'processing' and the response goes; the
    # deferred job (or, after a crash, the sweep cron) flips it to 'received'.
    inbox = await _insert_item(
      session, {**row_values, "status": "processing", "extracted_data": None, "extraction_skipped": False, "matched_supplier_id": None}
    )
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
    )
  )
  extracted = extraction["data"]
  raw_text = extraction.get("rawText")
  if not skip_extraction and sliced is not None and page_count is not None:
    extracted["pages"] = {"total": page_count, "analyzed": max_pages}

  # Supplier match by org-nr, then VAT number, then case-insensitive name (no AI fuzz).
  matched_supplier_id = await match_supplier_id(session, company_id, extracted.get("supplier") or {})
  inbox = await _insert_item(
    session,
    {
      **row_values,
      "status": "received",
      "extracted_data": _jsonb(extracted),
      "extraction_skipped": skip_extraction,
      "matched_supplier_id": matched_supplier_id,
    },
  )

  await mirror_extraction_to_document(
    session, doc_id, {"data": extracted, "rawText": raw_text, "model": extraction.get("model"), "skipped": skip_reason or extraction.get("skipped")}
  )
  await _attempted(session, company_id, correlation_id, doc_id, inbox["id"], extracted, raw_text, skip_extraction, skip_reason, page_count)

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


async def _insert_item(session: AsyncSession, values: dict[str, Any]) -> dict[str, Any]:
  columns = ", ".join(values)
  params = ", ".join(f"CAST(:{k} AS jsonb)" if k in _JSONB_COLUMNS else f":{k}" for k in values)
  binds = {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in values.items()}
  for key in ("company_id", "user_id", "document_id", "matched_transaction_id", "matched_supplier_id", "whatsapp_message_id"):
    if binds.get(key) is not None:
      binds[key] = uuid.UUID(str(binds[key]))
  if binds.get("email_received_at") is not None and isinstance(binds["email_received_at"], str):
    binds["email_received_at"] = datetime.fromisoformat(binds["email_received_at"].replace("Z", "+00:00"))
  inserted = await repository.fetch(session, f"INSERT INTO invoice_inbox_items ({columns}) VALUES ({params}) RETURNING *", binds)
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


async def run_deferred_extraction(session: AsyncSession, job: dict[str, Any], buffer: bytes | None = None) -> None:
  """Extract, then CAS-flip the 'processing' row to 'received' (a user retry or the sweep may have claimed it first;
  their result wins). Extraction failures become the empty skeleton, as on the synchronous path. Never raises."""
  try:
    if buffer is None:
      stored = await document_service.download_document_object(job["storagePath"], job["companyId"])
      if stored.error is not None or stored.data is None:
        raise RuntimeError(f"Deferred extraction download failed: {stored.error}")
      buffer = stored.data

    extracted: dict[str, Any] = empty_result()
    raw_text: str | None = None
    model: str | None = None
    extraction_skipped = False
    skip_reason: str | None = None
    try:
      sliced = slice_pdf_for_extraction(buffer, job["maxAutoExtractPages"]) if job["gatedByPageCount"] else None
      if job["gatedByPageCount"] and sliced is None:
        extraction_skipped = True
        skip_reason = "too_many_pages"
      else:
        result = await purchasing.extract_invoice_fields(
          buffer=sliced if sliced is not None else bytes(buffer),
          mime_type=job["fileType"],
          file_name=job["fileName"],
          own_company=await purchasing.fetch_own_company_identity(session, job["companyId"]),
        )
        extracted = result["data"]
        raw_text = result.get("rawText")
        model = result.get("model")
        if result.get("skipped"):
          extraction_skipped = True
          skip_reason = result["skipped"]
        if sliced is not None and job.get("pageCount") is not None:
          extracted["pages"] = {"total": job["pageCount"], "analyzed": job["maxAutoExtractPages"]}
    except Exception as err:
      log.error("[invoice-inbox] Deferred extraction failed:", {"error": error_message(err)})  # noqa: TRY400 - the TS console.error, no traceback

    matched_supplier_id = await match_supplier_id(session, job["companyId"], extracted.get("supplier") or {})
    claimed = await repository.fetch(
      session,
      """
        UPDATE invoice_inbox_items
           SET status = 'received', extracted_data = CAST(:data AS jsonb), extraction_skipped = :skipped, matched_supplier_id = CAST(:s AS uuid)
         WHERE id = CAST(:id AS uuid) AND status = 'processing'
        RETURNING id
      """,
      {"data": _jsonb(extracted), "skipped": extraction_skipped, "s": matched_supplier_id, "id": job["itemId"]},
    )
    if claimed.error is not None:
      log.error("[invoice-inbox] Deferred extraction flip failed:", claimed.error)
      return
    if not claimed.rows:
      return

    await mirror_extraction_to_document(session, job["documentId"], {"data": extracted, "rawText": raw_text, "model": model, "skipped": skip_reason})
    await _attempted(
      session,
      job["companyId"],
      job["correlationId"],
      job["documentId"],
      job["itemId"],
      extracted,
      raw_text,
      extraction_skipped,
      skip_reason,
      job.get("pageCount"),
    )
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
