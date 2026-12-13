"""Everything about one document an agent or an API client can ask for on top of the file itself
(src/lib/documents/read/document-detail.ts): its page text, the current reading, what it is linked to and how it came
in. One read answers "what is this document" for a client that cannot open a URL (MCP gnubok_get_document_content with
include, v1 GET /documents/{id}?include=...).

Each part is opt-in, so the default answer of both doors is what it was. Every query filters by company_id.

Nothing here reads the file or calls a model: the text part serves the pages already stored (document_pages) and says
which pages have none, so a client knows when only the file itself (vision) or gnubok_read_document, which reads on the
spot, can answer. The TS read the parts (and the links' holders) at once; one session runs one statement at a time, so
here they run in turn.
"""

import math
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, NotRequired, TypedDict, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import service as arkiv
from api.arkiv.untrusted import DOCUMENT_TEXT_NOTICE, fence_document_text, fence_nullable
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.common.js_error import js_str
from api.common.js_json import to_js_value
from api.common.zod import js_trim
from api.documents import arrivals as intake_arrivals
from api.documents import repository
from api.documents.read.types import reader_for_mime
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.money import to_double

type DocumentDetailPart = Literal["text", "reading", "links", "arrivals"]
DOCUMENT_DETAIL_PARTS: tuple[DocumentDetailPart, ...] = get_args(DocumentDetailPart.__value__)

# Characters of page text per answer when the caller names no max_chars.
DOCUMENT_TEXT_DEFAULT_CHARS = 20_000
DOCUMENT_TEXT_MIN_CHARS = 200
DOCUMENT_TEXT_MAX_CHARS = 100_000
# Pages per answer at most, as gnubok_read_document serves them.
DOCUMENT_TEXT_PAGES_PER_CALL = 20
# An arrival's message text (a mail body) is cut here in this read; the arrival keeps all of it.
DOCUMENT_ARRIVAL_TEXT_CHARS = 4_000
# Rows per linked kind: a document is held by a handful of records, never hundreds.
_LINK_LIMIT = 50

DOCUMENT_READING_NOTE = "A model's reading of the file, not the file. The page text is the source: check amounts, dates and parties against it before booking."


class DocumentDetailRow(TypedDict):
  """The document row both doors read before asking for any part."""

  id: Any
  original_id: Any
  mime_type: str | None
  page_count: int | None
  pages_read_at: Any
  read_error: str | None
  doc_type: str | None
  admission_state: str | None
  extracted_data: Any
  extracted_at: Any
  extraction_model: str | None
  journal_entry_id: Any
  journal_entry_line_id: Any


type DocumentTextStatus = Literal["read", "not_read", "no_text", "unreadable", "structured"]


class DocumentTextHints(TypedDict):
  file: str
  readNow: NotRequired[str]


# How an arrival's original is requested (intake/arrivals.ts ArrivalOriginalRequest); the raw signed URL without it.
type ArrivalOriginalRequest = Callable[[str], dict[str, Any]]


class DocumentDetailOptions(TypedDict, total=False):
  include: Sequence[str]
  from_page: int | None
  max_chars: int | float | None
  # How an arrival's original is requested; the raw signed URL without it. The TS's storageClient has no counterpart:
  # the documents bucket is the server's own (api.documents.arrivals).
  to_request: ArrivalOriginalRequest | None
  # How this door names the file and a read on the spot, for the text part's hint: MCP says signed_url and
  # gnubok_read_document, v1 the download endpoint.
  hints: DocumentTextHints | None


_DEFAULT_HINTS: DocumentTextHints = {"file": "the file itself"}


class ParsedParts(TypedDict):
  parts: list[DocumentDetailPart]
  invalid: list[str]


def parse_document_detail_parts(value: Any) -> ParsedParts:
  """The parts named in `value`: a list (MCP) or a comma-separated string (a query string). Unknown names come back in
  `invalid`, never silently dropped."""
  if value is None or value == "":
    return {"parts": [], "invalid": []}
  raw = value if isinstance(value, list) else value.split(",") if isinstance(value, str) else [value]
  parts: list[DocumentDetailPart] = []
  invalid: list[str] = []
  for entry in raw:
    name = js_trim(entry) if isinstance(entry, str) else js_str(entry)
    if not name:
      continue
    if name in DOCUMENT_DETAIL_PARTS:
      if name not in parts:
        parts.append(name)  # type: ignore[arg-type]
    else:
      invalid.append(name)
  return {"parts": parts, "invalid": invalid}


def clamp_document_text_chars(value: int | float | None) -> int:
  """max_chars as asked, held inside the bounds; the answer says which value was used."""
  if value is None or not math.isfinite(value):
    return DOCUMENT_TEXT_DEFAULT_CHARS
  return min(DOCUMENT_TEXT_MAX_CHARS, max(DOCUMENT_TEXT_MIN_CHARS, math.floor(value)))


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _utf16_slice(value: str, end: int) -> str:
  return value.encode("utf-16-le", "surrogatepass")[: end * 2].decode("utf-16-le", "surrogatepass")


def _text(value: Any) -> Any:
  """A uuid as its string and a timestamp as PostgREST serialised it, for the row the door read."""
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, datetime):
    return postgres_json_timestamptz(value if value.tzinfo else value.replace(tzinfo=UTC))
  return value


async def read_document_detail(session: AsyncSession, company_id: Any, doc: DocumentDetailRow, options: DocumentDetailOptions) -> dict[str, Any]:
  """readDocumentDetail: the parts `options.include` names, with the notice when any carries text from the file or its
  sender. Raises when a part cannot be read, never answering an empty part."""
  want = set(options.get("include") or [])
  if not want:
    return {}
  from_page = options.get("from_page")
  text_part = (
    await _read_text_part(
      session,
      company_id,
      doc,
      from_page=max(1, math.floor(from_page if from_page is not None else 1)),
      max_chars=clamp_document_text_chars(options.get("max_chars")),
      hints=options.get("hints") or _DEFAULT_HINTS,
    )
    if "text" in want
    else None
  )
  reading = await _read_reading_part(session, company_id, doc) if "reading" in want else None
  links = await read_links_part(session, company_id, doc) if "links" in want else None
  arrivals = await _read_arrivals_part(session, company_id, doc, options) if "arrivals" in want else None
  out: dict[str, Any] = {}
  if text_part:
    out["text"] = text_part
  if reading:
    out["reading"] = reading
  if links:
    out["links"] = links
  if arrivals is not None:
    out["arrivals"] = arrivals
  if text_part or reading or arrivals is not None:
    out["notice"] = DOCUMENT_TEXT_NOTICE
  return out


async def _fetch_rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  fetched = await repository.fetch(session, sql, params)
  if fetched.error is not None:
    raise db_error(fetched.error)
  return [{k: to_js_value(v) for k, v in row.items()} for row in fetched.rows]


async def _read_text_part(
  session: AsyncSession, company_id: Any, doc: DocumentDetailRow, *, from_page: int, max_chars: int, hints: DocumentTextHints
) -> dict[str, Any]:
  last_asked = from_page + DOCUMENT_TEXT_PAGES_PER_CALL - 1
  rows = [
    row
    for row in await _fetch_rows(
      session,
      """
        SELECT page_no, text, reader, has_text_layer FROM document_pages
        WHERE company_id = :c AND document_id = CAST(:d AS uuid) AND page_no >= :from_page AND page_no <= :last_asked
        ORDER BY page_no ASC
      """,
      {"c": company_id, "d": str(doc["id"]), "from_page": from_page, "last_asked": last_asked},
    )
    if len(row["text"] or "") > 0
  ]

  # Whole pages until the budget runs out; the first page is always served, cut at max_chars when it alone is longer.
  pages: list[dict[str, Any]] = []
  used = 0
  stopped_at: int | None = None
  for row in rows:
    full = row["text"] or ""
    full_length = _utf16_len(full)
    room = max_chars - used
    if pages and full_length > room:
      stopped_at = row["page_no"]
      break
    cut = full_length > room
    page_text = _utf16_slice(full, room) if cut else full
    page: dict[str, Any] = {
      "page_no": row["page_no"],
      "text": fence_document_text(page_text, {"page": row["page_no"]}),
      "reader": row["reader"],
      "has_text_layer": row["has_text_layer"] is True,
    }
    if cut:
      page["truncated"] = True
      page["chars"] = full_length
    pages.append(page)
    used += _utf16_len(page_text)
    if cut:
      break

  page_count = doc["page_count"]
  last_served = pages[-1]["page_no"] if pages else None
  page_cut = any(p.get("truncated") for p in pages)
  # The range this answer speaks for: up to the page the budget stopped before, else every page asked that the
  # document has.
  last_stored = rows[-1]["page_no"] if rows else None
  if stopped_at is not None:
    covered_to = stopped_at - 1
  elif page_cut and last_served is not None:
    covered_to = last_served
  elif page_count is not None:
    covered_to = min(last_asked, page_count)
  else:
    covered_to = last_stored if last_stored is not None else from_page - 1
  served = {p["page_no"] for p in pages}
  pages_needing_vision = [n for n in range(from_page, covered_to + 1) if n not in served]

  more = covered_to < page_count if page_count is not None else stopped_at is not None or last_stored == last_asked
  next_page = covered_to + 1 if more else None

  structured = reader_for_mime(doc["mime_type"]) == "structured"
  status: DocumentTextStatus = (
    "read" if pages else "structured" if structured else "unreadable" if doc["read_error"] else "not_read" if not doc["pages_read_at"] else "no_text"
  )
  file = hints["file"]
  read_now = hints.get("readNow")
  if status == "not_read":
    hint: str | None = f"Not read yet: open {file} with vision{f', or {read_now}' if read_now else ''}."
  elif status == "structured":
    hint = f"A structured file (XML or JSON): its content is {file}."
  elif status in ("unreadable", "no_text"):
    hint = f"No stored text on these pages: open {file} with vision."
  elif pages_needing_vision:
    hint = f"Some pages have no stored text (pages_needing_vision): open {file} with vision for those."
  else:
    hint = None

  out: dict[str, Any] = {
    "status": status,
    "page_count": page_count,
    "from_page": from_page,
    "max_chars": max_chars,
    "pages": pages,
    "next_page": next_page,
    "truncated": stopped_at is not None or page_cut,
    "pages_needing_vision": pages_needing_vision,
  }
  if status == "unreadable" and doc["read_error"]:
    out["read_error"] = doc["read_error"]
  if hint:
    out["hint"] = hint
  return out


async def _read_reading_part(session: AsyncSession, company_id: Any, doc: DocumentDetailRow) -> dict[str, Any]:
  found = await _fetch_rows(
    session,
    """
      SELECT doc_type, to_json(confidence) #>> '{}' AS confidence, relevance, decided_by, model, language, is_multi_document, summary,
        to_json(created_at) #>> '{}' AS created_at
      FROM document_classifications
      WHERE company_id = :c AND document_id = CAST(:d AS uuid) AND is_current = true
    """,
    {"c": company_id, "d": str(doc["id"])},
  )
  c = found[0] if found else None
  extracted_at = _text(doc["extracted_at"])
  return {
    "doc_type": doc["doc_type"],
    "admission_state": doc["admission_state"],
    "classification": {
      "doc_type": c["doc_type"],
      "confidence": to_double(c["confidence"]),
      "relevance": c["relevance"],
      "decided_by": c["decided_by"],
      "model": c["model"],
      "language": c["language"],
      "is_multi_document": c["is_multi_document"] is True,
      "summary": fence_nullable(c["summary"]),
      "classified_at": c["created_at"],
    }
    if c
    else None,
    # Outside the brain no extracted field is served, only what the document is (decision 2026-09-24: agents read the
    # text for what is in it). extracted_at is stamped on every attempt; a failed one leaves the data null.
    "extraction": {"data": doc["extracted_data"], "model": doc["extraction_model"], "extracted_at": extracted_at}
    if arkiv.is_arkiv_brain_enabled(company_id) and extracted_at
    else None,
    "note": DOCUMENT_READING_NOTE,
  }


def _number_or_null(value: Any) -> float | None:
  return None if value is None else to_double(value)


_INBOX_COLUMNS = "id, status, source, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id"


async def read_links_part(session: AsyncSession, company_id: Any, doc: dict[str, Any]) -> dict[str, Any]:
  """The links part alone, for a reader that holds only the document's id and verifikat link (MCP gnubok_get_record):
  `doc` needs id, journal_entry_id and journal_entry_line_id."""
  brain = arkiv.is_arkiv_brain_enabled(company_id)
  document_id = str(doc["id"])
  params = {"c": company_id, "d": document_id, "limit": _LINK_LIMIT}
  journal_entry_id = _text(doc.get("journal_entry_id"))
  entry = (
    await _fetch_rows(
      session,
      """
        SELECT id, voucher_series, voucher_number, entry_date, status, description FROM journal_entries
        WHERE company_id = :c AND id = CAST(:id AS uuid)
      """,
      {"c": company_id, "id": journal_entry_id},
    )
    if journal_entry_id
    else []
  )
  transactions = await _fetch_rows(
    session,
    "SELECT id, date, amount, currency, description, journal_entry_id FROM transactions WHERE company_id = :c AND document_id = CAST(:d AS uuid) LIMIT :limit",
    params,
  )
  inbox_file = await _fetch_rows(
    session, f"SELECT {_INBOX_COLUMNS} FROM invoice_inbox_items WHERE company_id = :c AND document_id = CAST(:d AS uuid) LIMIT :limit", params
  )
  inbox_xml = await _fetch_rows(
    session, f"SELECT {_INBOX_COLUMNS} FROM invoice_inbox_items WHERE company_id = :c AND channel_context->>'peppol_xml_document_id' = :d LIMIT :limit", params
  )
  supplier_invoices = await _fetch_rows(
    session,
    """
      SELECT id, supplier_invoice_number, invoice_date, status, total, currency, registration_journal_entry_id FROM supplier_invoices
      WHERE company_id = :c AND document_id = CAST(:d AS uuid) LIMIT :limit
    """,
    params,
  )
  expense_claims = await _fetch_rows(
    session,
    "SELECT id, expense_date, status, amount_sek, journal_entry_id FROM expense_claims WHERE company_id = :c AND document_id = CAST(:d AS uuid) LIMIT :limit",
    params,
  )
  # Outside the brain no link it made is served (decision 2026-09-23).
  records = (
    await _fetch_rows(
      session,
      """
        SELECT target_kind, target_id, basis, method FROM document_links
        WHERE company_id = :c AND document_id = CAST(:d AS uuid) AND retired_at IS NULL LIMIT :limit
      """,
      params,
    )
    if brain
    else []
  )
  e = entry[0] if entry else None

  def inbox(rows: list[dict[str, Any]], held_as: Literal["file", "peppol_xml"]) -> list[dict[str, Any]]:
    return [
      {
        "inbox_item_id": row["id"],
        "held_as": held_as,
        "status": row["status"],
        "source": row["source"],
        "matched_transaction_id": row["matched_transaction_id"],
        "created_journal_entry_id": row["created_journal_entry_id"],
        "created_supplier_invoice_id": row["created_supplier_invoice_id"],
      }
      for row in rows
    ]

  out: dict[str, Any] = {
    "journal_entry": {
      "journal_entry_id": journal_entry_id,
      "journal_entry_line_id": _text(doc.get("journal_entry_line_id")),
      "voucher": format_voucher(e) if e else "",
      "entry_date": e["entry_date"] if e else None,
      "status": e["status"] if e else None,
      "description": e["description"] if e else None,
    }
    if journal_entry_id
    else None,
    "transactions": [
      {
        "transaction_id": t["id"],
        "date": t["date"],
        "amount": _number_or_null(t["amount"]),
        "currency": t["currency"],
        "description": t["description"],
        "journal_entry_id": t["journal_entry_id"],
      }
      for t in transactions
    ],
    "inbox_items": [*inbox(inbox_file, "file"), *inbox(inbox_xml, "peppol_xml")],
    "supplier_invoices": [
      {
        "supplier_invoice_id": s["id"],
        "supplier_invoice_number": s["supplier_invoice_number"],
        "invoice_date": s["invoice_date"],
        "status": s["status"],
        "total": _number_or_null(s["total"]),
        "currency": s["currency"],
        "registration_journal_entry_id": s["registration_journal_entry_id"],
      }
      for s in supplier_invoices
    ],
    "expense_claims": [
      {
        "expense_claim_id": x["id"],
        "expense_date": x["expense_date"],
        "status": x["status"],
        "amount_sek": _number_or_null(x["amount_sek"]),
        "journal_entry_id": x["journal_entry_id"],
      }
      for x in expense_claims
    ],
  }
  if brain:
    out["records"] = [{"record_ref": f"{link['target_kind']}:{link['target_id']}", "basis": link["basis"], "method": link["method"]} for link in records]
  return out


async def _read_arrivals_part(session: AsyncSession, company_id: Any, doc: DocumentDetailRow, options: DocumentDetailOptions) -> list[dict[str, Any]]:
  """How the document came in: the arrivals of this document and, for a later version, of the first one (a new version
  replaces, it does not arrive), as GET /documents/{id}/arrivals answers them. A mail body is cut to
  DOCUMENT_ARRIVAL_TEXT_CHARS here."""
  document_id = str(doc["id"])
  original_id = _text(doc["original_id"])
  document_ids = [document_id, *([original_id] if original_id and original_id != document_id else [])]
  arrivals = await intake_arrivals.list_arrivals_for_outputs(session, company_id, [{"kind": "document", "id": i} for i in document_ids])
  summaries = await intake_arrivals.summarise_arrivals(session, arrivals, to_request=options.get("to_request"))
  out: list[dict[str, Any]] = []
  for summary in summaries:
    arrival = {**summary, "original_url_headers": summary.get("original_url_headers") or {}}
    message_text = arrival.get("message_text")
    if message_text and _utf16_len(message_text) > DOCUMENT_ARRIVAL_TEXT_CHARS:
      arrival = {**arrival, "message_text": _utf16_slice(message_text, DOCUMENT_ARRIVAL_TEXT_CHARS), "message_text_truncated": True}
    out.append(arrival)
  return out
