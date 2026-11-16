"""Read documents and store their pages (port of src/lib/documents/read/store.ts).

A document row is the TS ReadableDocumentRow as a dict: id, company_id, storage_path, mime_type, and the lane fields
(created_at, journal_entry_id, journal_entry_line_id, doc_type, pages_read_at, read_error); a row without them reads
as live. Outcomes are the TS StoreOutcome objects as dicts: `{status: 'read', pages, reader, partial?}`,
`{status: 'skipped', reason}` or `{status: 'error', reason}`.

Every write runs in a savepoint (repository.fetch): each PostgREST call of the TS was its own statement, and a refused
write (the period-lock trigger on a stamp) only failed that call.
"""

import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from api.ai import get_ai_status
from api.ai.meter import with_ai_meter
from api.ai.types import AiMeter, AiTier
from api.arkiv import service as arkiv
from api.bookkeeping import service as bookkeeping
from api.common.js_error import js_slice
from api.common.logger import create_logger
from api.documents import repository
from api.documents.preview import documents_bucket, kept_preview
from api.documents.read import lanes, router
from api.documents.read.types import READER_UNAVAILABLE, ReaderUnavailableError, ReadOptions, ReadOutcome, reader_for_mime

log = create_logger("documents/read")

type StoreOutcome = dict[str, Any]
type ReadableDocumentRow = dict[str, Any]

# The lane columns of document_attachments (ReadableDocumentRow), written out at every select.
READABLE_COLUMNS = "id, company_id, storage_path, mime_type, created_at, journal_entry_id, journal_entry_line_id, doc_type, pages_read_at, read_error"


def is_reader_unavailable(out: StoreOutcome) -> bool:
  return out["status"] == "error" and out["reason"].startswith(READER_UNAVAILABLE)


# Reasons the backfill retries later: the model was gated or unconfigured when the row was read.
RETRY_REASONS = ["ai_gated", "ai_unconfigured", "partial:ai_gated", "partial:ai_unconfigured", "partial:budget"]


def _message(err: BaseException) -> str:
  return str(err)


async def read_and_store_document(
  session: Any,
  doc: ReadableDocumentRow,
  *,
  allow_model: bool | None = None,
  max_model_pages: int | None = None,
  tier: AiTier | None = None,
) -> StoreOutcome:
  """Read one document and store its pages. Idempotent: pages for the document are replaced, and pages_read_at is
  stamped on every outcome about the document so the backfill moves on (read_error names why when no or only some
  pages were produced). A reader that could not be loaded is an outcome about the environment: nothing is stamped and
  the document stays unread. Never touches the file itself. The model is called only for companies in the Arkiv
  rollout; text layers are read for everyone."""
  allow = allow_model if allow_model is not None else arkiv.is_arkiv_enabled(doc.get("company_id"))
  doc_id = str(doc["id"])
  company_id = doc.get("company_id")
  if not company_id:
    return await _stamp(session, doc_id, {"status": "skipped", "reason": "no_company"}, None)
  company_id = str(company_id)
  kind = reader_for_mime(doc.get("mime_type"))
  if kind is None:
    return await _stamp(session, doc_id, {"status": "skipped", "reason": "unsupported_mime"}, None)
  if kind == "structured":
    return await _stamp(session, doc_id, {"status": "skipped", "reason": "structured"}, None)

  # A photo the viewer already sized is read from that JPEG: no second HEIC decode, no second resize.
  preview = await kept_preview(documents_bucket(), {"id": doc_id, "company_id": company_id}) if kind == "claude_vision" else None
  mime = doc.get("mime_type")
  if preview is not None:
    data = preview
    mime = "image/jpeg"
  else:
    stored = await bookkeeping.download_document_object(doc["storage_path"], company_id)
    if stored.error is not None or stored.data is None:
      return await _stamp(session, doc_id, {"status": "error", "reason": f"download_failed: {stored.error if stored.error is not None else 'no data'}"}, None)
    data = stored.data

  try:
    opts = ReadOptions(allow_model=allow, max_model_pages=max_model_pages, tier=tier)

    async def read() -> ReadOutcome:
      return await router.read_document_bytes(data, mime, opts)

    outcome = await with_ai_meter(AiMeter(feature="document_read", company_id=company_id), read)
  except ReaderUnavailableError as err:
    # Not stamped: the document is fine, the reader is missing. It stays unread for the next run.
    reason = _message(err)
    log.warn("reader unavailable, document left unread", {"doc": doc_id, "mime": doc.get("mime_type"), "reason": reason})
    return {"status": "error", "reason": f"{READER_UNAVAILABLE}: {js_slice(reason, 300)}"}
  except Exception as err:
    reason = _message(err)
    log.warn("read failed", {"doc": doc_id, "mime": doc.get("mime_type"), "reason": reason})
    return await _stamp(session, doc_id, {"status": "error", "reason": f"read_failed: {js_slice(reason, 300)}"}, None)
  if not outcome.ok:
    # Stamped with the reason: the backfill's retry pass picks ai_* rows up again once the company is in the rollout
    # and a model is configured.
    return await _stamp(session, doc_id, {"status": "skipped", "reason": outcome.skipped}, 0)

  rows = [
    {
      "company_id": company_id,
      "document_id": doc_id,
      "page_no": p.page_no,
      "text": storable_text(p.text),
      "words": [{"t": storable_text(w.t), "x0": w.x0, "y0": w.y0, "x1": w.x1, "y1": w.y1} for w in p.words] if p.words else None,
      "page_width": p.page_width,
      "page_height": p.page_height,
      "reader": p.reader,
      "has_text_layer": p.has_text_layer,
    }
    for p in outcome.pages
  ]
  deleted = await repository.fetch(session, "DELETE FROM document_pages WHERE document_id = :d", {"d": doc_id})
  if deleted.error is not None:
    return await _stamp(session, doc_id, {"status": "error", "reason": f"pages_delete_failed: {deleted.error['message']}"}, None)
  inserted = await repository.fetch(
    session,
    """
      INSERT INTO document_pages (company_id, document_id, page_no, text, words, page_width, page_height, reader, has_text_layer)
      SELECT r.company_id, r.document_id, r.page_no, r.text, r.words, r.page_width, r.page_height, r.reader, r.has_text_layer
      FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
        company_id uuid, document_id uuid, page_no integer, text text, words jsonb, page_width real, page_height real,
        reader text, has_text_layer boolean
      )
    """,
    {"rows": json.dumps(rows)},
  )
  if inserted.error is not None:
    return await _stamp(session, doc_id, {"status": "error", "reason": f"pages_insert_failed: {inserted.error['message']}"}, None)
  # The meter (phase 9e): every page read, and the model's pages once more as the costly kind. Every read path passes
  # here.
  await arkiv.record_arkiv_usage(session, company_id, "pages_read", len(rows))
  vision_pages = sum(1 for r in rows if r["reader"] == "claude_vision")
  if vision_pages > 0:
    await arkiv.record_arkiv_usage(session, company_id, "pages_vision", vision_pages)
  read_outcome: StoreOutcome = {"status": "read", "pages": len(rows), "reader": outcome.reader}
  if outcome.partial:
    read_outcome["partial"] = f"partial:{outcome.partial}"
  return await _stamp(session, doc_id, read_outcome, outcome.page_count)


_CONTROL_RE = re.compile("[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")
# In a Python str every surrogate code point is unpaired (a pair is one astral character).
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def storable_text(s: str) -> str:
  """What a reader found, made storable. Postgres holds no NUL in text and rejects it (and an unpaired surrogate)
  inside jsonb with "unsupported Unicode escape sequence"; some PDFs carry both in their text layer. Other control
  characters go too: they are never content. Tabs and newlines stay."""
  return _SURROGATE_RE.sub("�", _CONTROL_RE.sub("", s))


def plan_for_document(doc: ReadableDocumentRow, now: datetime | None = None) -> lanes.ReadPlan | None:
  """The lane's plan for this document now: None when nothing more is read up front."""
  return lanes.read_plan_for(
    lane=lanes.read_lane_for(doc, now),
    in_rollout=arkiv.is_arkiv_enabled(doc.get("company_id")),
    doc_type=doc.get("doc_type"),
    pages_read=bool(doc.get("pages_read_at")),
    tied=lanes.is_booked(doc),
  )


async def read_document_by_plan(session: Any, doc: ReadableDocumentRow, now: datetime | None = None) -> tuple[lanes.ReadPlan | None, StoreOutcome | None]:
  """Read what the lane says to read. The runner and the backfill both come through here. (plan, outcome)."""
  plan = plan_for_document(doc, now)
  if plan is None:
    return None, None
  return plan, await read_and_store_document(session, doc, allow_model=plan.allow_model, max_model_pages=plan.max_model_pages, tier=plan.tier)


async def _stamp(session: Any, document_id: str, outcome: StoreOutcome, page_count: int | None) -> StoreOutcome:
  read_error = outcome.get("partial") if outcome["status"] == "read" else outcome["reason"]
  stamped = await repository.fetch(
    session,
    "UPDATE document_attachments SET pages_read_at = :at, page_count = :n, read_error = :e WHERE id = :d",
    {"at": datetime.now(UTC), "n": page_count, "e": read_error, "d": document_id},
  )
  if stamped.error is not None:
    log.warn("stamp failed", {"doc": document_id, "err": stamped.error["message"]})
  return outcome


type OnRead = Callable[[ReadableDocumentRow, StoreOutcome], Awaitable[None]]


async def read_unread_documents(
  session: Any,
  limit: int,
  *,
  budget_ms: int | None = None,
  budget_pages_per_day: int | None = None,
  now: datetime | None = None,
  on_read: OnRead | None = None,
  commit: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, int]:
  """Backfill, in the order someone is waiting and each document read by its lane (phase 9f): unread documents of the
  companies in the rollout, then their documents whose model pages were gated, unconfigured or over budget last time
  (only when a model is configured, and for voucher-tied history only while the company's daily page budget,
  ARKIV_BACKFILL_PAGES_PER_DAY, has room), then the newest unread documents of everyone else, text layers only. The
  platform holds far more unread files than one run reads, so without that order a company switched on today waits
  behind every other archive. budget_ms stops the batch between documents. `commit` (the cron passes its session's)
  makes each document's pages and stamp durable once it is counted, as each PostgREST write was."""
  at = now or datetime.now(UTC)
  budget = max(0, int(budget_pages_per_day or 0))
  counts = {"processed": 0, "read": 0, "skipped": 0, "errors": 0}
  started_at = time.monotonic()

  def spent_time() -> bool:
    return counts["processed"] >= limit or (budget_ms is not None and (time.monotonic() - started_at) * 1000 >= budget_ms)

  async def tally(doc: ReadableDocumentRow, out: StoreOutcome) -> None:
    counts["processed"] += 1
    if out["status"] == "read":
      counts["read"] += 1
      # The caller queues what follows a read (the classification); the store stays free of the queue.
      if on_read is not None:
        await on_read(doc, out)
    elif out["status"] == "skipped":
      counts["skipped"] += 1
    else:
      counts["errors"] += 1
    if commit is not None:
      await commit()

  async def walk_by_plan(docs: list[ReadableDocumentRow]) -> bool:
    """False when the reader is missing: that fails every document the same way, so stop and try again next run."""
    for doc in docs:
      if spent_time():
        return True
      plan = plan_for_document(doc, at)
      # History costs the model only while the company has a budget; without one the backfill reads text layers and a
      # question reads the rest.
      out = (
        await read_and_store_document(
          session, doc, allow_model=plan.allow_model and (plan.lane == "live" or budget > 0), max_model_pages=plan.max_model_pages, tier=plan.tier
        )
        if plan is not None
        else {"status": "skipped", "reason": "lane_done"}
      )
      await tally(doc, out)
      if is_reader_unavailable(out):
        return False
    return True

  # The shelf is on for every company: nobody goes first, and everyone's gated rows are retried under the budget.
  if not spent_time() and get_ai_status().configured:
    room = limit - counts["processed"]
    # Oldest stamp first, leaving out rows the stamp cannot land on: a gated document on a locked period was read
    # again with the model every run and led the next batch (prod 2026-09-24: 19 rows took every run's budget).
    retry = await repository.document_retry_candidates(session, RETRY_REASONS, room * 4)
    if retry.error is not None:
      raise RuntimeError(f"fetch retry documents failed: {retry.error['message']}")
    # Vision pages already spent today per company, read once and kept as the pass spends more.
    spent: dict[str, int] = {}

    async def room_today(company_id: str) -> int:
      if budget <= 0:
        return 0
      if company_id not in spent:
        fetched = await repository.fetch(
          session,
          "SELECT units FROM arkiv_usage_daily WHERE company_id = :c AND activity = 'pages_vision' AND day = CAST(CAST(:day AS text) AS date)",
          {"c": company_id, "day": at.astimezone(UTC).date().isoformat()},
        )
        units = fetched.first.get("units") if fetched.first is not None else None
        spent[company_id] = int(units or 0)
      return budget - spent.get(company_id, 0)

    taken = 0
    for doc in retry.rows:
      if taken >= room or spent_time():
        break
      company_id = doc.get("company_id")
      if not company_id or not arkiv.is_arkiv_enabled(company_id):
        continue
      lane = lanes.read_lane_for(doc, at)
      tier = lanes.history_reader_tier()
      plan: dict[str, Any] | None
      if lane == "live":
        plan = None if lanes.is_booked(doc) else {"allow_model": True, "max_model_pages": None}
      elif await room_today(company_id) <= 0:
        plan = None
      elif lane == "history_loose":
        if not doc.get("doc_type"):
          plan = {"allow_model": True, "max_model_pages": 1, "tier": tier}
        elif lanes.is_acting_type(doc.get("doc_type")):
          plan = {"allow_model": True, "max_model_pages": None, "tier": tier}
        else:
          plan = None
      else:
        plan = {"allow_model": True, "max_model_pages": None, "tier": tier}
      if plan is None:
        continue
      taken += 1
      out = await read_and_store_document(session, doc, **plan)
      await tally(doc, out)
      if is_reader_unavailable(out):
        return counts
      if lane != "live" and out["status"] == "read":
        spent[company_id] = spent.get(company_id, 0) + out["pages"]

  if spent_time():
    return counts
  # Only documents the stamp can land on: a bank response is never read, and a row on a locked period or an archived
  # reset source refuses the update, so it stayed the newest unread and was read again every run (prod 2026-09-24:
  # backlog reads down to 3 a day). Those are read when someone opens them.
  unread = await repository.document_backfill_candidates(session, limit - counts["processed"])
  if unread.error is not None:
    raise RuntimeError(f"fetch unread documents failed: {unread.error['message']}")
  await walk_by_plan(unread.rows)
  return counts
