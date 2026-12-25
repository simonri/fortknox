"""Bank file imports as arrivals: the statement kept as it came, and one arrival per import that entered the books (port
of src/lib/import/bank-file/arrival.ts).

The dashboard reads a file in two requests: parse receives the file, execute receives its rows. So the original is
archived at parse, under a key derived from the file's content hash (the file_hash that identifies the import), and
previewing it again reuses one object. The arrival is recorded at execute, when the rows entered, and points at that
object. The v1 import receives the file and imports it in one request, so it archives and records together.

Key: documents/{company_id}/arrivals/bank_file/{file_hash}/{file name}, in the documents bucket (BFL 7 kap: never
overwritten, never deleted). No arrival_outputs per row: every transaction carries bank_file_import_id, this arrival's
source_ref. Best effort throughout: nothing here raises, and a failure never fails the parse or the import.
"""

import hashlib
import re
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.documents import arrivals
from api.documents.arrivals import ArrivalOriginalRef

log = create_logger("import/bank-file/arrival")

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_SHA256 = re.compile(r"[0-9a-f]{64}")


def bank_file_original_path(company_id: UUID | str, file_hash: str | None, filename: str | None) -> str | None:
  """bankFileOriginalPath: the storage key of a bank file's original, or None for an id or hash that cannot name one."""
  if not _UUID.fullmatch(str(company_id)) or not _SHA256.fullmatch(file_hash or ""):
    return None
  return f"documents/{company_id}/arrivals/bank_file/{file_hash}/{arrivals.safe_arrival_file_name(filename or 'bankfil')}"


async def _describe_stored_original(path: str) -> ArrivalOriginalRef | None:
  """What is actually stored at `path`: the hash, size and type of those bytes."""
  stored = await bookkeeping.download_documents_bucket_object(path)
  if stored.data is None:
    return None
  return {"path": path, "sha256": hashlib.sha256(stored.data).hexdigest(), "size": len(stored.data), "mime": stored.content_type or None}


async def archive_bank_file_original(
  company_id: UUID | str, *, file_hash: str, filename: str, data: bytes, mime: str | None = None
) -> ArrivalOriginalRef | None:
  """archiveBankFileOriginal: keep a bank file as it came. A second upload of the same file finds the first object (no
  overwrite) and describes that one. Where it is, or None (logged) when it could not be kept."""
  path = bank_file_original_path(company_id, file_hash, filename)
  if path is None:
    return None
  try:
    content_type = mime or "application/octet-stream"
    error = await bookkeeping.upload_documents_bucket_object(path, data, content_type, upsert=False)
    if error is None:
      return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "mime": content_type}
    # Most often an earlier preview of the same file already stored it.
    stored = await _describe_stored_original(path)
    if stored is None:
      log.warn("bank file original could not be archived", {"companyId": str(company_id), "reason": error})
    return stored
  except Exception as err:
    log.warn("bank file original archive threw", {"companyId": str(company_id), "reason": error_message(err)})
    return None


async def record_bank_file_arrival(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  import_id: str,
  file_hash: str,
  filename: str,
  file_format: str,
  transaction_count: int,
  imported_count: int,
  date_from: str | None,
  date_to: str | None,
  fetched_by: dict[str, Any],
  via: Literal["app", "partner_api"],
  original: ArrivalOriginalRef | None = None,
) -> None:
  """recordBankFileArrival: the arrival of one import. `original` is the archive the caller just made; without it the
  object stored at parse is read back. A file whose original is missing still gets its arrival, marked as such."""
  try:
    if original is None:
      path = bank_file_original_path(company_id, file_hash, filename)
      original = await _describe_stored_original(path) if path else None
    source_meta: dict[str, Any] = {
      "via": via,
      "bank_file_import_id": import_id,
      "filename": filename,
      "file_hash": file_hash,
      "format": file_format,
      "transaction_count": transaction_count,
      "imported_count": imported_count,
      "date_from": date_from,
      "date_to": date_to,
    }
    delivery: dict[str, Any] = {
      "company_id": str(company_id),
      "source": "bank_file",
      "source_ref": import_id,
      "received_at": datetime.now(UTC),
      "fetched_by": fetched_by,
      "source_meta": source_meta,
    }
    if original is None:
      source_meta["original_missing"] = "not_archived"
    else:
      delivery["original_ref"] = original
    await arrivals.record_arrival(session, delivery)  # type: ignore[arg-type]
  except Exception as err:
    log.warn("bank file arrival could not be recorded", {"companyId": str(company_id), "entityId": import_id, "reason": error_message(err)})
