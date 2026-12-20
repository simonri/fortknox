"""Mirror an inbox extraction outcome onto document_attachments (extracted_data / extracted_at / extraction_model)
(port of src/extensions/general/invoice-inbox/lib/mirror-extraction.ts, ported early by purchasing.api.02; its test
file stays purchasing.api.03's).

The invoice inbox owns extraction for the documents it ingests and the document-extraction handler yields to it, so
the inbox writes the same columns the handler would have, with the one model call it made. Never raises: a failed
mirror leaves the document row unstamped, which the UI tolerates. The TS wrote with the service client; here the write
runs in a savepoint on the caller's session.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.documents import repository

log = create_logger("invoice-inbox-mirror")


async def mirror_extraction_to_document(session: AsyncSession, document_id: str, outcome: dict[str, Any]) -> None:
  """`outcome`: {data, rawText, model?, skipped?}."""
  try:
    skipped = outcome.get("skipped")
    succeeded = not skipped and outcome.get("rawText") is not None and outcome.get("data") is not None
    extraction_model = f"skipped:{skipped}" if skipped else (outcome.get("model") or "invoice-inbox") if succeeded else "failed:no_raw_text"
    fetched = await repository.fetch(
      session,
      """
        UPDATE document_attachments SET extracted_data = CAST(:data AS jsonb), extracted_at = :at, extraction_model = :m
         WHERE id = CAST(:id AS uuid)
      """,
      {
        "data": js_stringify(to_js_value(outcome["data"])) if succeeded else None,
        "at": datetime.now(UTC),
        "m": extraction_model,
        "id": str(document_id),
      },
    )
    if fetched.error is not None:
      log.warn("mirror failed", {"doc": document_id, "extractionModel": extraction_model, "err": fetched.error.get("message")})
  except Exception as err:
    log.warn("mirror threw", {"doc": document_id, "err": error_message(err)})


# Owned by purchasing.delta.08 (mirror-extraction.ts at the pin); stubs so documents.delta.02's port of its new test
# file imports them (stubs/documents.csv).
def extraction_stamp(outcome: dict[str, Any]) -> str:
  raise PortStub("src/lib/documents/inbox-extraction/mirror-extraction.ts:extractionStamp")


def provider_unavailable_stamp(attempt: int) -> str:
  raise PortStub("src/lib/documents/inbox-extraction/mirror-extraction.ts:providerUnavailableStamp")


def provider_unavailable_attempt(stamp: str | None) -> int | None:
  raise PortStub("src/lib/documents/inbox-extraction/mirror-extraction.ts:providerUnavailableAttempt")
