"""Mirror an inbox extraction outcome onto document_attachments (extracted_data / extracted_at / extraction_model)
(port of src/lib/documents/inbox-extraction/mirror-extraction.ts at f55bc8614).

The invoice inbox owns extraction for the documents it ingests and the document-extraction handler yields to it, so
the inbox writes the same columns the handler would have, with the one model call it made. Never raises: a failed
mirror leaves the document row unstamped, which the UI tolerates. The TS wrote with the service client; here the write
runs in a savepoint on the caller's session.
"""

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.documents import repository

log = create_logger("invoice-inbox-mirror")


PROVIDER_UNAVAILABLE_STAMP = "failed:provider_unavailable"
"""The stamp of a reading the AI provider could not take, distinct from failed:no_raw_text (every other failed call), so an
outage is never read as an unreadable document and only these are retried by the inbox sweep. The first reading carries
no number; a retry appends its attempt (failed:provider_unavailable:2)."""

_PROVIDER_UNAVAILABLE_RETRY = re.compile(r"^failed:provider_unavailable:([0-9]+)\Z")


def provider_unavailable_stamp(attempt: int) -> str:
  return PROVIDER_UNAVAILABLE_STAMP if attempt <= 1 else f"{PROVIDER_UNAVAILABLE_STAMP}:{attempt}"


def provider_unavailable_attempt(stamp: str | None) -> int | None:
  """The attempt a provider_unavailable stamp records, or None for any other stamp."""
  if stamp == PROVIDER_UNAVAILABLE_STAMP:
    return 1
  match = _PROVIDER_UNAVAILABLE_RETRY.match(stamp or "")
  return int(match.group(1)) if match else None


def is_read_outcome(outcome: dict[str, Any]) -> bool:
  """Whether the outcome is a reading: the model answered and nothing was skipped."""
  return not outcome.get("skipped") and outcome.get("rawText") is not None and outcome.get("data") is not None


def extraction_stamp(outcome: dict[str, Any]) -> str:
  """The extraction_model stamp for an outcome."""
  if outcome.get("skipped"):
    return f"skipped:{outcome['skipped']}"
  if is_read_outcome(outcome):
    return outcome.get("model") or "invoice-inbox"
  if outcome.get("failure") == "provider_unavailable":
    attempt = outcome.get("attempt")
    return provider_unavailable_stamp(attempt if attempt is not None else 1)
  return "failed:no_raw_text"


async def mirror_extraction_to_document(session: AsyncSession, document_id: str, outcome: dict[str, Any]) -> None:
  """`outcome`: {data, rawText, model?, skipped?, failure?, attempt?}. `failure` is why a call that was made failed
  (api.documents.extraction_failure); `attempt` which reading of this document a provider_unavailable failure was: 1 for
  the upload's, 2 and up for the inbox sweep's retries."""
  try:
    succeeded = is_read_outcome(outcome)
    extraction_model = extraction_stamp(outcome)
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
