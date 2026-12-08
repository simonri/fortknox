"""Arkiv: every uploaded document gets a read job at arrival (port of src/lib/events/handlers/document-read-handler.ts).

The worker reads it into page text and, for companies in the rollout, classifies and extracts it. Nothing here waits
on a model, and a failure to queue never fails the upload: it raises to the event bus, which logs it as an error with the
event type and this consumer's name (in a savepoint of its own) and keeps it from the upload, and the read backfill cron
picks up anything left unread.

A structured archive (a bank response, an XML payload) is the record itself and is never read into pages: it gets no
job.
"""

from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import service as documents_service
from api.events.bus import EventBus, event_bus
from api.events.types import DocumentUploaded


async def enqueue_document_read(payload: DocumentUploaded, session: AsyncSession | None) -> None:
  document = payload.document
  company = document.get("company_id") or payload.company_id
  if not company:
    return
  if documents_service.reader_for_mime(document.get("mime_type")) == "structured":
    return
  await documents_service.enqueue_document_job(session, str(company), str(document["id"]), "read")  # type: ignore[arg-type]


def register_document_read_handler(bus: EventBus = event_bus) -> Callable[[], None]:
  return bus.on("document.uploaded", enqueue_document_read, consumer_id="document-read")
