"""The inbox sweep's one automatic re-read (port of src/extensions/general/invoice-inbox/lib/provider-retry.ts): a
document whose reading failed because the AI provider could not take the call (stamped failed:provider_unavailable) is
read again, a few documents per pass and a capped number of times. Nothing else is ever retried here: a document that
failed for any other reason fails the same way again, and keeps its visible failed:no_raw_text and "Läs igen" for a
person to act on.

Attempts are counted in the document's own stamp: failed:provider_unavailable is the upload's reading (attempt 1),
failed:provider_unavailable:2 and :3 the retries. extracted_at is when the latest attempt started; the gap before the
next one is measured from it.

One retry:
  1. claims the document with a compare-and-set on the stamp and extracted_at it was selected with, writing the next
     attempt's stamp and now. The claim is committed before anything is spent, so a run that dies mid-reading cannot
     keep a document in the retry set, and an overlapping sweep run leaves it.
  2. applies the upload path's gates (the ai capability, sandbox): a company that may not have it read gets the skip
     stamp its upload would have had, and no call is made.
  3. reads it with read_for_inbox, the deferred upload worker's reading. The pass's readings run side by side, each on a
     session of its own; every write is made on the sweep's.
  4. on a reading, writes it onto the inbox item with a compare-and-set on the updated_at the item was selected with
     (still received, still not booked), and only then mirrors it onto the document. Any write to the item in between, a
     person's correction above all, wins and the reading is dropped. Another provider failure keeps the claimed stamp;
     any other failure or skip gets its own stamp, which ends the retries.
"""

import asyncio
import time
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict, get_args

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.ai import config as ai_config
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping import document_service
from api.common.js_error import error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.common.pdf.number_text import js_date_parse_ms
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.documents import repository
from api.documents.inkorg_items import ReadingRetry
from api.documents.person_corrections import keep_person_choices
from api.supplier_invoices import upload_and_extract
from api.supplier_invoices.mirror_extraction import (
  extraction_stamp,
  is_read_outcome,
  mirror_extraction_to_document,
  provider_unavailable_attempt,
  provider_unavailable_stamp,
)
from api.supplier_invoices.upload_and_extract import InboxReading
from api.suppliers.match import match_supplier_id

log = create_logger("invoice-inbox/provider-retry")

_MINUTE = 60 * 1000

PROVIDER_RETRY_GAPS_MS = (15 * _MINUTE, 120 * _MINUTE)
"""The least time before each retry, measured from the start of the attempt before it: 15 minutes before the second
reading, two hours before the third."""

PROVIDER_RETRY_MAX_ATTEMPTS = len(PROVIDER_RETRY_GAPS_MS) + 1
"""Readings of one document in all, the upload's included."""

PROVIDER_RETRY_WINDOW_MS = 14 * 24 * 60 * _MINUTE
"""Only items filed this recently are retried. The retries themselves end within about two hours of the upload, by the
cap; the window is wider so an operator can re-queue an outage's backlog by restamping its documents."""

PROVIDER_RETRY_BATCH = 3
"""Documents read per sweep pass."""


def reading_retry_of(stamp: str | None, item_created_at: str | None, now: float | None = None) -> ReadingRetry | None:
  """What the Inkorg says about an empty reading, from its document's stamp and the item's age: the same cap and window
  the sweep's selection uses, so the page never promises a reading the sweep will not make. `now` is milliseconds since
  the epoch."""
  attempt = provider_unavailable_attempt(stamp)
  if attempt is None:
    return None
  at = time.time() * 1000 if now is None else now
  filed_at = js_date_parse_ms(item_created_at) if item_created_at else None
  if attempt >= PROVIDER_RETRY_MAX_ATTEMPTS or filed_at is None or filed_at <= at - PROVIDER_RETRY_WINDOW_MS:
    return "exhausted"
  return "scheduled" if attempt == 1 else "scheduled_later"


class ProviderRetrySummary(TypedDict):
  attempted: int
  """Documents claimed for a retry this pass."""
  read: int
  """Retries whose reading landed on the inbox item."""
  unavailable: int
  """Retries the provider again could not take (the claimed stamp stands)."""


type RetryOutcome = Literal["read", "unavailable", "failed", "skipped", "gated", "refused", "lost", "ineligible"]
"""read: the reading landed. unavailable: the provider failed again. failed / skipped: any other failure or skip, stamped
as such. gated: the company may not have it read. refused: the item changed while it was read. lost: another run or a
person got to the document first. ineligible: not a provider failure under the cap after all."""

type Row = dict[str, Any]

_CANDIDATES = """
  SELECT i.id::text AS id, i.company_id::text AS company_id, i.correlation_id::text AS correlation_id, i.created_at, i.updated_at, i.extracted_data,
         i.matched_supplier_id::text AS matched_supplier_id, i.email_subject, i.email_received_at,
         d.id::text AS doc_id, d.company_id::text AS doc_company_id, d.storage_path, d.mime_type, d.file_name, d.extraction_model, d.extracted_at
    FROM invoice_inbox_items i
    JOIN document_attachments d ON d.id = i.document_id
   WHERE i.status = 'received' AND i.extraction_skipped = false
     AND i.created_supplier_invoice_id IS NULL AND i.created_journal_entry_id IS NULL
     AND i.extracted_data -> 'personFields' IS NULL
     AND i.created_at > :since
     AND d.extraction_model = :stamp AND d.extracted_data IS NULL AND d.extracted_at < :cutoff
   ORDER BY i.created_at LIMIT :batch
"""


def _at(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC)


async def _select_candidates(session: AsyncSession, now: float) -> list[Row]:
  """The items due a retry: still received, never booked, read by nothing but the failed call (no person's correction on
  the item, no reading on the document), filed within the window, whose document's last attempt was a provider failure
  older than that attempt's gap. One select per attempt number, each with its own gap; none at the cap."""
  due: list[Row] = []
  for attempt, gap in enumerate(PROVIDER_RETRY_GAPS_MS, start=1):
    fetched = await repository.fetch(
      session,
      _CANDIDATES,
      {"since": _at(now - PROVIDER_RETRY_WINDOW_MS), "stamp": provider_unavailable_stamp(attempt), "cutoff": _at(now - gap), "batch": PROVIDER_RETRY_BATCH},
    )
    if fetched.error is not None:
      log.error("provider retry select failed", {"attempt": attempt, "error": fetched.error.get("message")})
      continue
    due.extend(fetched.rows)
  return sorted(due, key=lambda row: row["created_at"])[:PROVIDER_RETRY_BATCH]


async def _restamp(session: AsyncSession, document_id: str, claimed_stamp: str, stamp: str) -> None:
  """Replace the claimed stamp with the attempt's real outcome, guarded so it never lands on a document that got a
  reading or a correction meanwhile."""
  fetched = await repository.fetch(
    session,
    """
      UPDATE document_attachments SET extraction_model = :stamp, extracted_at = :at
       WHERE id = CAST(:id AS uuid) AND extraction_model = :claimed AND extracted_data IS NULL
    """,
    {"stamp": stamp, "at": datetime.now(UTC), "id": document_id, "claimed": claimed_stamp},
  )
  if fetched.error is not None:
    log.warn("provider retry restamp failed", {"doc": document_id, "stamp": stamp, "error": fetched.error.get("message")})


async def _record_attempt(session: AsyncSession, row: Row, attempt: int, outcome: RetryOutcome) -> None:
  if not row["correlation_id"]:
    return
  try:
    await append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=row["company_id"],
        correlation_id=row["correlation_id"],
        aggregate_type="Document",
        aggregate_id=row["doc_id"],
        event_type="DocumentExtractionRetried",
        payload={"inbox_item_id": row["id"], "document_id": row["doc_id"], "attempt": attempt, "outcome": outcome, "reason": "provider_unavailable"},
        actor={"type": "system", "id": "invoice-inbox-sweep"},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    log.warn("provider retry history append failed", {"item": row["id"], "error": error_message(err)})


async def _claim(session: AsyncSession, row: Row) -> tuple[int, bytes] | RetryOutcome:
  """Claim the document, apply the gates and fetch the file: the attempt number and the bytes, or how the retry ended."""
  stamp, selected_at = row["extraction_model"], row["extracted_at"]
  attempt = provider_unavailable_attempt(stamp)
  # Belt and braces: the select asks for exactly this, and the cap holds even if it did not. The item's file is read for
  # the item's company only: a document of another company is not this item's.
  if row["doc_company_id"] != row["company_id"] or selected_at is None or attempt is None or attempt >= PROVIDER_RETRY_MAX_ATTEMPTS:
    return "ineligible"
  next_attempt = attempt + 1
  claimed_stamp = provider_unavailable_stamp(next_attempt)
  claimed = await repository.fetch(
    session,
    """
      UPDATE document_attachments SET extraction_model = :claimed, extracted_at = :at
       WHERE id = CAST(:id AS uuid) AND extraction_model = :stamp AND extracted_at = :selected_at AND extracted_data IS NULL
      RETURNING id
    """,
    {"claimed": claimed_stamp, "at": datetime.now(UTC), "id": row["doc_id"], "stamp": stamp, "selected_at": selected_at},
  )
  if claimed.error is not None:
    log.warn("provider retry claim failed", {"doc": row["doc_id"], "error": claimed.error.get("message")})
    return "lost"
  if not claimed.rows:
    return "lost"
  await session.commit()

  # The upload path's gates, decided now: the company may have lost the ai capability or turned into a sandbox since.
  gate = None
  if not await capabilities.has_capability(session, row["company_id"], CAPABILITY.ai):
    gate = "no_ai_entitlement"
  elif await upload_and_extract.is_sandbox_company(session, row["company_id"]):
    gate = "sandbox"
  if gate is not None:
    await _restamp(session, row["doc_id"], claimed_stamp, extraction_stamp({"data": None, "rawText": None, "skipped": gate}))
    return "gated"

  # Only a key inside the item's company is read (storage_key.py).
  if not row["storage_path"]:
    log.error("provider retry download failed", {"doc": row["doc_id"], "error": "no storage path"})
    return "failed"
  stored = await document_service.download_document_object(row["storage_path"], row["company_id"])
  if stored.error is not None or stored.data is None:
    # Storage is ours, not the document's: the claimed stamp stands, and the capped attempts bound how often it is tried.
    log.error("provider retry download failed", {"doc": row["doc_id"], "error": str(stored.error) if stored.error is not None else "empty"})
    return "failed"
  return next_attempt, stored.data


def _own_session() -> AbstractAsyncContextManager[AsyncSession]:
  from api.worker import AsyncSessionMaker

  return AsyncSessionMaker()


async def _read(row: Row, buffer: bytes) -> InboxReading:
  file_type = row["mime_type"] or "application/octet-stream"
  max_pages = upload_and_extract.max_pages_for_auto_extract()
  page_count = upload_and_extract.count_pdf_pages(buffer) if file_type == "application/pdf" else None
  received = row["email_received_at"]
  async with _own_session() as own:
    return await upload_and_extract.read_for_inbox(
      own,
      {
        "companyId": row["company_id"],
        "fileName": row["file_name"] or "document",
        "fileType": file_type,
        "pageCount": page_count,
        "gatedByPageCount": page_count is not None and page_count > max_pages,
        "maxAutoExtractPages": max_pages,
        # The mail it came with, as on its first reading (crm#1749).
        "emailContext": upload_and_extract.email_context_of({"subject": row["email_subject"], "receivedAt": received}),
      },
      buffer,
    )


async def _store(session: AsyncSession, row: Row, attempt: int, reading: InboxReading) -> RetryOutcome:
  outcome = {
    "data": reading.extracted,
    "rawText": reading.raw_text,
    "model": reading.model,
    "skipped": reading.skip_reason,
    "failure": reading.failure,
    "attempt": attempt,
  }
  if not is_read_outcome(outcome):
    if reading.failure == "provider_unavailable" and not reading.extraction_skipped:
      await _record_attempt(session, row, attempt, "unavailable")
      return "unavailable"
    await _restamp(session, row["doc_id"], provider_unavailable_stamp(attempt), extraction_stamp(outcome))
    ended: RetryOutcome = "skipped" if reading.extraction_skipped else "failed"
    await _record_attempt(session, row, attempt, ended)
    return ended

  # A purchase category a person chose on the empty item rides along, as on every replacement of a reading.
  next_ = keep_person_choices(row["extracted_data"], reading.extracted)
  matched = await match_supplier_id(session, row["company_id"], next_.get("supplier") or {})
  written = await repository.fetch(
    session,
    """
      UPDATE invoice_inbox_items SET extracted_data = CAST(:data AS jsonb), matched_supplier_id = CAST(:supplier AS uuid)
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'received' AND updated_at = :updated_at
         AND created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL
      RETURNING id
    """,
    {
      "data": js_stringify(to_js_value(next_)),
      # Only a positive match is written: a supplier picked by hand stays.
      "supplier": matched or row["matched_supplier_id"],
      "id": row["id"],
      "c": row["company_id"],
      "updated_at": row["updated_at"],
    },
  )
  if written.error is not None or not written.rows:
    if written.error is not None:
      log.warn("provider retry write failed", {"item": row["id"], "error": written.error.get("message")})
    await _record_attempt(session, row, attempt, "refused")
    return "refused"

  await mirror_extraction_to_document(session, row["doc_id"], outcome)
  await _record_attempt(session, row, attempt, "read")
  await agent_service.propose_bank_match_for_inbox_item(session, row["company_id"], row["id"])
  return "read"


def _threw(row: Row, err: BaseException) -> RetryOutcome:
  log.error("provider retry threw", {"item": row["id"], "error": error_message(err)})
  return "failed"


async def _retry_all(session: AsyncSession, candidates: list[Row]) -> list[RetryOutcome]:
  outcomes: list[RetryOutcome] = []
  claimed: list[tuple[Row, int, bytes]] = []
  for row in candidates:
    try:
      result = await _claim(session, row)
    except Exception as err:
      outcomes.append(_threw(row, err))
      continue
    if isinstance(result, tuple):
      claimed.append((row, *result))
    else:
      outcomes.append(result)
  # No transaction stays open while the readings run, for minutes each.
  await session.commit()
  readings = await asyncio.gather(*(_read(row, buffer) for row, _, buffer in claimed), return_exceptions=True)
  for (row, attempt, _), reading in zip(claimed, readings, strict=True):
    if isinstance(reading, BaseException):
      outcomes.append(_threw(row, reading))
      continue
    try:
      outcomes.append(await _store(session, row, attempt, reading))
    except Exception as err:
      outcomes.append(_threw(row, err))
    await session.commit()
  return outcomes


async def retry_provider_unavailable_readings(session: AsyncSession, now: float | None = None) -> ProviderRetrySummary:
  """Read again the inbox documents the AI provider could not read, within the attempt cap and the gaps. Never raises.
  Commits the session as it goes. `now` is milliseconds since the epoch."""
  summary: ProviderRetrySummary = {"attempted": 0, "read": 0, "unavailable": 0}
  try:
    # A deployment with no AI backend has nothing to retry with.
    if not ai_config.get_ai_status().configured:
      return summary
    candidates = await _select_candidates(session, time.time() * 1000 if now is None else now)
    if not candidates:
      return summary
    outcomes = await _retry_all(session, candidates)
    tally = {name: outcomes.count(name) for name in get_args(RetryOutcome.__value__)}
    summary["attempted"] = len(outcomes) - tally["lost"] - tally["ineligible"]
    summary["read"] = tally["read"]
    summary["unavailable"] = tally["unavailable"]
    log.info("provider retry pass", {"candidates": len(candidates), **tally})
  except Exception as err:
    log.error("provider retry pass failed", {"error": error_message(err)})  # noqa: TRY400 - the TS log line, no traceback
  return summary
