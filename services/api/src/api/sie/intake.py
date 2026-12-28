"""The file of an SIE import request: sent with the form, or uploaded straight to storage first (readSIEIntakeFile and
readSIERequestFile of src/lib/import/sie-intake.ts), and archiveSIEIntakeText, which archives the text the server
fetched from a provider in the same place.

An object of Accounted's `sie-files` bucket at path P is the file-storage key `sie-files/P`, as for the documents
bucket."""

import asyncio
import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from starlette.datastructures import FormData, UploadFile

from api.common.file_storage import file_storage
from api.sie.file_extensions import has_sie_file_extension
from api.sie.import_jobs import SIEIntakeNotFoundError, SIEIntakePathError, SIEJobValidationError
from api.sie.job_contract import FILE_BYTES

SIE_FILES_BUCKET: Final = "sie-files"
_INVALID_INTAKE = "Importens uppladdningslänk eller filnamn är ogiltigt."
_INTAKE_NAME = re.compile(r"[a-f0-9-]{36}\.se")


@dataclass(frozen=True, slots=True)
class SIERequestFile:
  name: str
  content: bytes
  content_type: str = "application/octet-stream"


def is_sie_intake_path(company_id: UUID | str, path: str) -> bool:
  """Only `<company>/sie-intake/<36 hex or dash>.se`: no other segment, no `..`."""
  prefix = f"{company_id}/sie-intake/"
  return path.startswith(prefix) and _INTAKE_NAME.fullmatch(path[len(prefix) :]) is not None


async def read_sie_intake_file(company_id: UUID | str, path: str, filename: str) -> SIERequestFile:
  if not is_sie_intake_path(company_id, path):
    raise SIEIntakePathError(_INVALID_INTAKE)
  if not has_sie_file_extension(filename) or len(filename) > 255:
    raise SIEJobValidationError(_INVALID_INTAKE)
  content = await file_storage().get(f"{SIE_FILES_BUCKET}/{path}")
  if content is None:
    raise SIEIntakeNotFoundError("Den uppladdade SIE-filen hittades inte.")
  if not content or len(content) > FILE_BYTES:
    raise SIEJobValidationError("SIE-filen måste vara mellan 1 byte och 50 MB.")
  return SIERequestFile(filename, content)


async def read_sie_request_file(form: FormData, company_id: UUID | str) -> SIERequestFile | None:
  path = form.get("storagePath")
  if isinstance(path, str):
    return await read_sie_intake_file(company_id, path, str(form.get("filename")))
  file = form.get("file")
  if not isinstance(file, UploadFile):
    return None
  return SIERequestFile(file.filename or "", await file.read(), file.content_type or "application/octet-stream")


class SIEArchiveUnavailableError(Exception):
  """Storage kept failing to keep a file that was itself fine, and holds nothing at its path. Transient: nothing was
  imported, so the same step can run again (SIE_INTAKE_ARCHIVE_UNAVAILABLE)."""

  def __init__(self) -> None:
    super().__init__("SIE-filen kunde inte arkiveras.")


ARCHIVE_RETRY_DELAYS: Final = (0.3, 1.2)
"""The waits (seconds) before uploading again after storage stored nothing."""


@dataclass(frozen=True, slots=True)
class ArchivedSIEText:
  path: str
  bytes: int


async def archive_sie_intake_text(company_id: UUID | str, content: str, *, retry_delays: Sequence[float] = ARCHIVE_RETRY_DELAYS) -> ArchivedSIEText:
  """Archive SIE text the server fetched itself (a provider migration) where a browser upload puts its file, and answer
  the path the import reads it back from, so the text never crosses a request or response body. The name comes from
  the content's sha256: the same export fetched again reuses the object instead of adding a copy to a bucket nothing
  deletes from (BFL 7 kap)."""
  data = content.encode("utf-8", errors="replace")
  if not data or len(data) > FILE_BYTES:
    raise SIEJobValidationError("SIE-filen måste vara mellan 1 byte och 50 MB.")
  digest = hashlib.sha256(data).hexdigest()
  path = f"{company_id}/sie-intake/{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}.se"
  key = f"{SIE_FILES_BUCKET}/{path}"
  for delay in (*retry_delays, None):
    # Only an identical object is a safe reuse: the same export fetched before, or this upload when storage kept it but
    # failed to answer. A different object is never overwritten, and no retry can change it.
    if await _holds(key, digest):
      return ArchivedSIEText(path, len(data))
    try:
      await file_storage().put(key, data, "text/plain")
      return ArchivedSIEText(path, len(data))
    except Exception:
      if await _holds(key, digest):
        return ArchivedSIEText(path, len(data))
      if delay is None:
        raise SIEArchiveUnavailableError from None
    await asyncio.sleep(delay)
  raise SIEArchiveUnavailableError


async def _holds(key: str, digest: str) -> bool:
  """Whether the object at `key` is the one named by `digest`; False when nothing readable is there."""
  try:
    stored = await file_storage().get(key)
  except Exception:
    return False
  if stored is None:
    return False
  if hashlib.sha256(stored).hexdigest() != digest:
    raise RuntimeError("SIE-filen kunde inte arkiveras.")
  return True


async def read_sie_job_source(job: Mapping[str, Any]) -> str:
  """readSIEJobSource: the text of the job's archived file (company_id, file_storage_path, file_hash), refused when it is not
  the file the job was submitted with."""
  digest = job["file_hash"]
  expected = f"{job['company_id']}/sie-jobs/{digest}.se"
  if job["file_storage_path"] != expected or not re.fullmatch(r"[a-f0-9]{64}", digest):
    raise SIEJobValidationError("Importens arkivlänk är ogiltig.")
  try:
    data = await file_storage().get(f"{SIE_FILES_BUCKET}/{expected}")
  except Exception:
    data = None
  if data is None or len(data) > FILE_BYTES:
    raise RuntimeError("Importens arkivfil kunde inte läsas.")
  content = data.decode("utf-8-sig", errors="replace")
  if hashlib.sha256(content.encode()).hexdigest() != digest:
    raise SIEJobValidationError("Importens arkivfil har ändrats.")
  return content
