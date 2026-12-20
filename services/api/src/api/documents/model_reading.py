"""src/lib/documents/model-reading.ts: the model's own reading of a document, as distinct from the reading a person
corrected.

document_attachments.extracted_data is the document's reading for every reader, so a person's correction in the inbox
is mirrored onto it (reading_correction.mirror_corrected_reading_to_document). Before the first correction overwrites
it, the model's reading is copied to document_attachments.model_reading with the extracted_at it belongs to; the
suggestion log reads it from there. A later extraction stamps a new extracted_at and writes extracted_data afresh,
which makes the kept copy stale without anyone clearing it.

Pure: no session, no I/O. extracted_at is compared as the text PostgREST serialised the timestamptz to (the caller
reads it with to_json), so the kept copy and the row's column are the same string while they belong together.
"""

import re
from typing import Any, TypedDict, TypeGuard

_NOT_A_READING = re.compile(r"^(skipped|failed):")


class ModelReading(TypedDict):
  extracted_data: dict[str, Any]
  extraction_model: str
  extracted_at: str | None


def is_model_extraction(model: object) -> TypeGuard[str]:
  """A stamp a model call wrote: not 'skipped:<reason>' / 'failed:<reason>', which mark a reading that never happened."""
  return isinstance(model, str) and len(model) > 0 and not _NOT_A_READING.match(model)


def _is_record(value: object) -> TypeGuard[dict[str, Any]]:
  return isinstance(value, dict)


def _current_kept(row: dict[str, Any]) -> ModelReading | None:
  """The kept copy, when it still belongs to the row's current extraction."""
  kept = row.get("model_reading")
  if not _is_record(kept) or not _is_record(kept.get("extracted_data")):
    return None
  model = kept.get("extraction_model")
  if not is_model_extraction(model):
    return None
  kept_at = kept.get("extracted_at")
  if kept_at != row.get("extracted_at"):
    return None
  return {"extracted_data": kept["extracted_data"], "extraction_model": model, "extracted_at": kept_at}


def _row_reading(row: dict[str, Any]) -> ModelReading | None:
  data, model = row.get("extracted_data"), row.get("extraction_model")
  if not _is_record(data) or not is_model_extraction(model):
    return None
  return {"extracted_data": data, "extraction_model": model, "extracted_at": row.get("extracted_at")}


def model_reading_of(row: dict[str, Any] | None) -> ModelReading | None:
  """What the model read on this document: the kept copy while it is current, else the row's own reading when a model
  wrote it, else None (never read, or only a person's reading is left)."""
  if not row:
    return None
  return _current_kept(row) or _row_reading(row)


def model_reading_to_keep(row: dict[str, Any]) -> ModelReading | None:
  """What a correction writes to model_reading before it replaces extracted_data: the row's reading when a model wrote
  it and no current copy is kept yet; None (leave the column alone) when a current copy already stands or there is no
  model reading to keep."""
  if _current_kept(row):
    return None
  return _row_reading(row)
