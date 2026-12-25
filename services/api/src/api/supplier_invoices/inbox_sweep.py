"""Crash recovery for the staged upload: port of src/extensions/general/invoice-inbox/lib/sweep.ts (purchasing.api.03,
ported early by purchasing.api.01 for the sweep cron).

The web upload inserts the inbox row as 'processing' and defers extraction to a worker that can die with its
instance. A row stuck in 'processing' is durable state with no live owner: the sweep flips it to 'received' with the
empty extraction skeleton so it becomes a normal manually-editable item. A crashed worker is never read again here: the
UI retry button covers that, and a cron that silently re-spends model tokens on every crash would hide the crashes.

The one exception is narrower than a crash: a reading the AI provider itself could not take (stamped
failed:provider_unavailable on the document) is read again by provider_retry.retry_provider_unavailable_readings.

Overlap with a slow live worker is safe: every mutation is a guarded claim on status='processing' (and extracted_data
still NULL), so the sweep and the worker never both win one row. Cross-company by design (the TS's service client).
"""

import datetime as dt
from typing import NotRequired, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices import provider_retry, route_from_arkiv
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.supplier_invoices.provider_retry import ProviderRetrySummary
from api.supplier_invoices.rows import to_json

log = structlog.get_logger("invoice-inbox/sweep")

# A deferred extraction is up to two model calls on up to 8 native PDF pages, so a live worker can be legitimately
# silent for several minutes; ten minutes clears the two-call worst case with margin.
PROCESSING_STUCK_MS = 10 * 60 * 1000
_BATCH = 50


class InboxSweepSummary(TypedDict):
  flipped: int
  """Stale 'processing' rows flipped to 'received' with the empty skeleton."""
  routed: NotRequired[int]
  """Queue rows whose document Arkiv classified as something not booked from here, sent to Arkiv (phase 7 catch-up)."""
  requeued: NotRequired[int]
  """Routed rows of companies that do not see the Dokument section, brought back to Underlag."""
  reread: NotRequired[ProviderRetrySummary]
  """Readings the AI provider could not take, read again (provider_retry)."""


async def run_inbox_sweep(session: AsyncSession) -> InboxSweepSummary:
  """One sweep pass. Never raises: each step runs in its own savepoint and logs its failure."""
  summary = await _flip_stale_processing(session)
  requeued = 0
  try:
    async with session.begin_nested():
      requeued = await route_from_arkiv.requeue_hidden_routed_items(session)
    if requeued > 0:
      log.info("brought routed rows back to underlag", requeued=requeued)
  except Exception as err:
    log.exception("routed row requeue failed", error=str(err))
  routed = 0
  try:
    async with session.begin_nested():
      routed = await route_from_arkiv.route_stale_queue_items(session)
    if routed > 0:
      log.info("routed stale queue rows to arkiv", routed=routed)
  except Exception as err:
    routed = 0
    log.exception("stale queue routing failed", error=str(err))
  # Last: its readings can take minutes, the steps above take milliseconds.
  reread = await provider_retry.retry_provider_unavailable_readings(session)
  return {**summary, "routed": routed, "requeued": requeued, "reread": reread}


async def _flip_stale_processing(session: AsyncSession) -> InboxSweepSummary:
  cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(milliseconds=PROCESSING_STUCK_MS)
  try:
    async with session.begin_nested():
      stale = (
        await session.execute(
          text(f"SELECT id FROM invoice_inbox_items WHERE status = 'processing' AND created_at < :cutoff LIMIT {_BATCH}"),
          {"cutoff": cutoff},
        )
      ).scalars()
      ids = [str(i) for i in stale]
  except Exception as err:
    log.exception("stale-processing select failed", error=str(err))
    return {"flipped": 0}
  if not ids:
    return {"flipped": 0}

  # CAS: the status guard keeps a just-finished worker's real result, and the extracted_data-still-NULL guard keeps
  # fields a caller PUT onto the row in the meantime; a row failing either guard is someone else's win.
  try:
    async with session.begin_nested():
      claimed = (
        await session.execute(
          text("""
            UPDATE invoice_inbox_items SET status = 'received', extracted_data = CAST(:empty AS jsonb), extraction_skipped = false
             WHERE id = ANY(CAST(:ids AS uuid[])) AND status = 'processing' AND extracted_data IS NULL
            RETURNING id
          """),
          {"empty": to_json(empty_result()), "ids": ids},
        )
      ).all()
  except Exception as err:
    log.exception("stale-processing flip failed", error=str(err))
    return {"flipped": 0}
  flipped = len(claimed)
  if flipped > 0:
    # Each of these is a reading that died with its worker: the person sees the item unread with no reason, and nothing
    # reads it again.
    log.error("inbox readings died before they finished, items left unread for manual entry", flipped=flipped, items=[str(r[0]) for r in claimed])
  return {"flipped": flipped}
