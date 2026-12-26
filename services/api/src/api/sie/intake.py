"""The file of an SIE import request: sent with the form, or uploaded straight to storage first (readSIEIntakeFile and
readSIERequestFile of src/lib/import/sie-intake.ts; archiving a provider's text there is import_export.api.11's).

An object of Accounted's `sie-files` bucket at path P is the file-storage key `sie-files/P`, as for the documents
bucket."""

import re
from dataclasses import dataclass
from typing import Final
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
  return SIERequestFile(file.filename or "", await file.read())
