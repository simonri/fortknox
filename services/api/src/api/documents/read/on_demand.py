"""A question reaches a document the lanes left unread or half read: read it now (port of
src/lib/documents/read/on-demand.ts)."""

from typing import Any
from uuid import UUID

from api.arkiv import service as arkiv
from api.common.logger import create_logger
from api.documents import repository
from api.documents import service as documents_service
from api.documents.locked_period import has_stored_pages
from api.documents.read import lanes, store

log = create_logger("documents/read/on-demand")

# OnDemandOutcome: a StoreOutcome, or `{status: 'skipped', reason: 'already_read' | 'not_found'}`.
type OnDemandOutcome = dict[str, Any]


async def ensure_document_read(session: Any, company_id: UUID | str, document_id: str) -> OnDemandOutcome:
  """Read the document now, in full, and let the pipeline type it afterwards. Reads what was already read as a no-op.
  The lanes' economy is that this is the only way a voucher-tied scan from years ago ever costs a model page."""
  fetched = await repository.fetch(
    session,
    f"SELECT {store.READABLE_COLUMNS} FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": document_id, "c": str(company_id)},
  )
  if fetched.error is not None:
    raise RuntimeError(f"document fetch failed: {fetched.error['message']}")
  if fetched.first is None:
    return {"status": "skipped", "reason": "not_found"}
  doc = repository.readable_row(fetched.first)
  if not lanes.needs_read_on_demand(doc):
    return {"status": "skipped", "reason": "already_read"}
  # Pages stored but never stamped: the period lock held the row (lib/documents/locked-period.ts). Read once, not on
  # every open.
  if not doc.get("pages_read_at") and await has_stored_pages(session, doc["id"]):
    return {"status": "skipped", "reason": "already_read"}
  # History is read by the history reader even when a question fetches it; a live document keeps the extraction tier.
  tier = None if lanes.read_lane_for(doc) == "live" else lanes.history_reader_tier()
  out = await store.read_and_store_document(session, doc, allow_model=arkiv.is_arkiv_enabled(doc.get("company_id")), max_model_pages=None, tier=tier)
  if out["status"] == "read" and not doc.get("doc_type") and doc.get("company_id") and arkiv.is_arkiv_enabled(doc["company_id"]):
    try:
      await documents_service.enqueue_document_job(session, doc["company_id"], doc["id"], "classify")
    except Exception as err:
      log.warn("classify not queued after on-demand read", {"doc": doc["id"], "reason": str(err)})
  return out
