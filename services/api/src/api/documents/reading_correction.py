"""src/lib/documents/reading-correction.ts: mirror a corrected reading of an inbox item (a person's field edit, an
agent's gnubok_set_inbox_extracted_data) onto its document's extracted_data, so every reader of the document row sees
the correction and not the model's value it replaced.

The model's own reading is copied to model_reading first, once (model_reading_to_keep): the suggestion log pairs what
the model read with what was booked, and extracted_data no longer holds it after this write. extracted_at and
extraction_model are left as the model stamped them.

Never raises, so it cannot fail the edit, which has already landed on the item. Each statement runs in a savepoint
(repository.fetch), so a refusal leaves the request's transaction usable. A document whose verifikat sits in a closed
or locked period is refused by enforce_period_lock_documents (every update of such a row, not only the link): that is
skipped and logged, and the item keeps the correction.
"""

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.documents import repository
from api.documents.locked_period import is_period_lock_refusal
from api.documents.model_reading import model_reading_to_keep

log = create_logger("document-reading-correction")

CorrectionMirrorOutcome = Literal["mirrored", "no_document", "locked", "failed"]

_READ = """
  SELECT id, extracted_data, to_json(extracted_at) #>> '{}' AS extracted_at, extraction_model, model_reading
  FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
"""
_WRITE = """
  UPDATE document_attachments SET extracted_data = CAST(:data AS jsonb)
  WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
"""
_WRITE_KEEPING = """
  UPDATE document_attachments SET extracted_data = CAST(:data AS jsonb), model_reading = CAST(:keep AS jsonb)
  WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
"""


async def mirror_corrected_reading_to_document(
  session: AsyncSession, *, document_id: str | None, company_id: Any, reading: dict[str, Any]
) -> CorrectionMirrorOutcome:
  if not document_id:
    return "no_document"
  try:
    read = await repository.fetch(session, _READ, {"id": str(document_id), "c": company_id})
    if read.error is not None:
      log.warn("correction mirror: document read failed", {"doc": str(document_id), "err": read.error.get("message")})
      return "failed"
    row = read.first
    if row is None:
      return "no_document"
    keep = model_reading_to_keep(row)
    params: dict[str, Any] = {"data": js_stringify(to_js_value(reading)), "id": str(document_id), "c": company_id}
    if keep:
      params["keep"] = js_stringify(to_js_value(keep))
    updated = await repository.fetch(session, _WRITE_KEEPING if keep else _WRITE, params)
    if updated.error is not None:
      if is_period_lock_refusal(updated.error.get("message")):
        log.info("correction mirror skipped: the document sits in a locked period", {"doc": str(document_id)})
        return "locked"
      log.warn("correction mirror failed", {"doc": str(document_id), "err": updated.error.get("message")})
      return "failed"
    return "mirrored"
  except Exception as err:
    log.warn("correction mirror threw", {"doc": str(document_id), "err": str(err)})
    return "failed"
