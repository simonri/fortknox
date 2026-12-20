"""AI document extraction (port of src/extensions/general/document-extraction/index.ts; the former extension is a
part of the documents module, enabled per deployment through api.integrations, PLAN 4.8).

Subscribes to `document.uploaded` and runs the configured extraction model on every uploaded receipt or invoice,
through the same extract_and_mirror the inbox uses (api.documents.inbox_extraction), writing the result to
document_attachments.extracted_data so the agent intent capture can use it without re-asking the user; the Underlag
item queued for the document while it was being read gets the reading too. Idempotent: skips when extracted_at is
already set.

Ownership: documents that enter through the invoice inbox are extracted by the inbox itself (`extraction_owner:
'invoice-inbox'`), and this handler yields; `'none'` is the uploader's explicit opt-out (it already holds the booking).

Every outcome that means "no extraction will ever happen here" is stamped as `skipped:<reason>` so the polling UI
stops at once: paywall (`no_ai_entitlement`), no AI configured (`ai_unconfigured`), self-generated documents
(`system_generated`), unsupported types.

The TS handler built its own service-role client (it ran outside the request); this one uses the emitter's session
when the registry hands one over, else a session of its own, committed at the end.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai import get_ai_status
from api.bookkeeping import service as bookkeeping
from api.common.logger import create_logger
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import CAPABILITY
from api.documents import repository
from api.documents.inbox_extraction import carry_reading_to_queued_items, extract_and_mirror
from api.integrations.types import Extension, ExtensionContext, ExtensionEventHandler
from api.supplier_invoices import service as purchasing

log = create_logger("document-extraction")

# Mime types the extraction can read (a vision model reads PDFs natively; OpenAI-compatible backends rasterize them).
# Anything else (HEIC, ZIP, TXT, bank JSON, ...) is skipped: extracted_at still gets stamped.
SUPPORTED_MIME_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif"})


@asynccontextmanager
async def _session(ctx: ExtensionContext | None) -> AsyncIterator[AsyncSession]:
  if ctx is not None:
    yield ctx.session
    return
  from api.worker import AsyncSessionMaker

  async with AsyncSessionMaker() as session:
    yield session
    await session.commit()


async def _stamp(session: AsyncSession, document_id: str, extraction_model: str) -> None:
  fetched = await repository.fetch(
    session,
    "UPDATE document_attachments SET extracted_at = :at, extraction_model = :m WHERE id = CAST(CAST(:d AS text) AS uuid)",
    {"at": datetime.now(UTC), "m": extraction_model, "d": document_id},
  )
  if fetched.error is not None:
    log.warn("stamp failed", {"doc": document_id, "extractionModel": extraction_model, "err": fetched.error["message"]})


async def handle_document_uploaded(payload: Any, ctx: ExtensionContext | None) -> None:
  document: dict[str, Any] = dict(payload.document)
  company_id = str(payload.company_id)
  owner = getattr(payload, "extraction_owner", None)
  if owner == "invoice-inbox":
    return
  async with _session(ctx) as session:
    if owner == "none":
      # The uploader already holds the booking (provider underlag import links each file to its posted verifikat): a
      # model pass would cost a paid call per file. Stamp so nothing polls.
      await _stamp(session, str(document["id"]), "skipped:opted_out")
      return
    await _extract_and_persist(session, document, company_id)


async def _extract_and_persist(session: AsyncSession, document: dict[str, Any], company_id: str) -> None:
  document_id = str(document["id"])
  # Cheap gates first, straight from the event payload: no DB round trip for the thousands of bank-statement JSON
  # documents a sync produces.
  mime_type = document.get("mime_type")
  if not mime_type or mime_type not in SUPPORTED_MIME_TYPES:
    await _stamp(session, document_id, "skipped:unsupported_mime")
    return
  # Documents the system produced itself (our own invoice PDFs, payment files, filings) carry nothing to extract.
  if document.get("upload_source") == "system":
    await _stamp(session, document_id, "skipped:system_generated")
    return

  # Idempotency guard: never re-extract a row that already has extracted_at.
  fetched = await repository.fetch(
    session, "SELECT id, mime_type, storage_path, extracted_at FROM document_attachments WHERE id = CAST(CAST(:d AS text) AS uuid)", {"d": document_id}
  )
  existing = fetched.first
  if fetched.error is not None or existing is None:
    log.warn("document not found, skipping extraction", {"doc": document_id, "err": fetched.error["message"] if fetched.error else None})
    return
  if existing["extracted_at"]:
    return

  # No AI configured on this deployment: stamp and stop, so the status route reports disabled on the first poll.
  if not get_ai_status().configured:
    await _stamp(session, document_id, "skipped:ai_unconfigured")
    return

  # Paywall: the free/manual tier never triggers paid extraction.
  if not await has_capability(session, company_id, CAPABILITY.ai):
    log.info("extraction skipped, ai capability not entitled", {"doc": document_id, "companyId": company_id})
    await _stamp(session, document_id, "skipped:no_ai_entitlement")
    return

  storage_path = existing["storage_path"]
  if not storage_path:
    log.warn("document has no storage_path, skipping", {"doc": document_id})
    await _stamp(session, document_id, "failed:no_storage_path")
    return

  # The service session can read any key, so only a key inside the company is read (storage-key.ts).
  stored = await bookkeeping.download_document_object_of_company(storage_path, company_id)
  if stored.error is not None or stored.data is None:
    log.warn("storage download failed", {"doc": document_id, "err": stored.error})
    await _stamp(session, document_id, "failed:storage_download")
    return

  try:
    # Reads and stamps in one step, the same stamp the inbox writes for the documents it owns: skipped:<reason> when
    # no model call was made, failed:no_raw_text when the call yielded nothing parseable, else the reading and the
    # model that answered.
    out = await extract_and_mirror(
      session,
      document_id,
      buffer=stored.data,
      mime_type=mime_type,
      file_name=document.get("file_name") or "document",
      own_company=await purchasing.fetch_own_company_identity(session, company_id),
    )
    # The same test the mirror stamps a reading by: a model call that answered and was parsed.
    if not out.get("skipped") and out.get("rawText") is not None and out.get("data") is not None:
      log.info("extraction persisted", {"doc": document_id, "model": out.get("model"), "companyId": company_id})
      await _fill_queued_items(session, company_id, document_id, out["data"])
  except Exception:
    # Stamped so nothing re-attempts it, then raised: nothing retries a failed:exception, so the event bus logs it as
    # an error with the event type and this consumer's name.
    await _stamp(session, document_id, "failed:exception")
    raise


async def _fill_queued_items(session: AsyncSession, company_id: str, document_id: str, reading: dict[str, Any]) -> None:
  """The Underlag item Arkiv queued for this document while it was being read gets the reading now
  (carry_reading_to_queued_items), with the supplier match and the bank check the inbox gives an item it read itself.
  Best effort: the reading is on the document either way, and the inbox list shows it from there."""
  from api.agent import service as agent
  from api.suppliers.match import match_supplier_id

  try:

    async def supplier_for() -> str | None:
      return await match_supplier_id(session, company_id, reading.get("supplier") or {})

    async with session.begin_nested():
      filled = await carry_reading_to_queued_items(session, company_id, document_id, reading, supplier_for=supplier_for)
    for item_id in filled:
      async with session.begin_nested():
        await agent.propose_bank_match_for_inbox_item(session, company_id, item_id, log)
    if filled:
      log.info("reading carried to queued items", {"doc": document_id, "items": len(filled)})
  except Exception as err:
    log.warn("carrying the reading to queued items failed", {"doc": document_id, "err": str(err)})


document_extraction_extension = Extension(
  id="document-extraction",
  name="AI document extraction",
  version="1.1.0",
  event_handlers=[ExtensionEventHandler(event_type="document.uploaded", handler=handle_document_uploaded)],
)
