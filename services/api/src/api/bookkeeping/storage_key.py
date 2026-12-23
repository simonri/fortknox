"""Which storage keys Fortknox follows for a row of a company (port of src/lib/core/documents/storage-key.ts).

A row's key is read, signed or removed only when it lies inside the row's own company:

  documents/{companyId}/...   the company's folder, every upload since 20260726092000
  documents/{userId}/{file}   the legacy uploader layout, one folder deep, for a document row only

A legacy key names no company; the database places it (guard_document_storage_path). The SQL repeats the folder rule
there and in create_document_version. Never followed: a key outside the documents/ root; a key with an empty, "." or
".." part; and a key holding a control character, \\, %, ? or #. A signed URL is built from the key as written, so a key
is followed only in the plain form uploads give it.
"""

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from api.bookkeeping import documents_bucket as bucket_module

DOCUMENTS_BUCKET = "documents"
DOCUMENTS_ROOT = "documents"

_UNSAFE_KEY_CHARACTER = re.compile(r"[\u0000-\u001f\u007f\\%?#]")


def is_plain_storage_key(storage_path: str | None) -> bool:
  """The plain form uploads give a key, in any bucket: no empty, "." or ".." part and no control character, \\, %, ? or #."""
  if not storage_path or _UNSAFE_KEY_CHARACTER.search(storage_path):
    return False
  return not any(part in ("", ".", "..") for part in storage_path.split("/"))


def _document_key_parts(storage_path: str | None) -> list[str] | None:
  if not is_plain_storage_key(storage_path):
    return None
  parts = str(storage_path).split("/")
  return parts if parts[0] == DOCUMENTS_ROOT else None


def _same_company(segment: str | None, company_id: str) -> bool:
  return segment is not None and segment.lower() == company_id.lower()


def is_company_folder_document_key(storage_path: str | None, company_id: UUID | str | None) -> bool:
  """The key lies in the company's own folder, documents/{companyId}/..."""
  parts = _document_key_parts(storage_path)
  return parts is not None and bool(company_id) and _same_company(parts[1] if len(parts) > 1 else None, str(company_id)) and len(parts) >= 3


def is_document_key_of_company(storage_path: str | None, company_id: UUID | str | None) -> bool:
  """Fortknox follows this key for a document row of this company, its folder
  (documents/{companyId}/..., at least one level below) or a legacy key one folder deep (documents/{userId}/{file})."""
  parts = _document_key_parts(storage_path)
  if not parts or not company_id:
    return False
  return len(parts) >= 3 if _same_company(parts[1] if len(parts) > 1 else None, str(company_id)) else len(parts) == 3


def document_storage_path_candidates(storage_path: str, company_id: UUID | str | None) -> list[str]:
  """Every key that could hold a document row's bytes, the stored pointer
  first; empty when the pointer is not the company's. A legacy pointer adds its company-scoped copy; no candidate is
  derived by taking a folder off a key."""
  if not company_id or not is_document_key_of_company(storage_path, company_id):
    return []
  parts = storage_path.split("/")
  if _same_company(parts[1], str(company_id)):
    return [storage_path]
  return [storage_path, "/".join([DOCUMENTS_ROOT, str(company_id).lower(), *parts[1:]])]


def legacy_source_of_document_key(storage_path: str, company_id: UUID | str, user_id: UUID | str | None) -> str | None:
  """The legacy key a company-scoped key was copied from: documents/{companyId}/{userId}/{file} came from
  documents/{userId}/{file}, the uploader being the row's user. None for any other key. Only for cleaning up after an
  erased row, and only when no row still names the key."""
  parts = _document_key_parts(storage_path)
  if not parts or not user_id or len(parts) != 4 or not _same_company(parts[1], str(company_id)) or parts[2] != str(user_id):
    return None
  return "/".join([DOCUMENTS_ROOT, str(user_id), parts[3]])


# signDocumentObject's and downloadDocumentObject's answer for a key outside the company: a 403, never a not found.
KEY_OUTSIDE_COMPANY = "storage key is not inside the document company"


@dataclass(frozen=True, slots=True)
class StoredObject:
  """A documents-bucket read: the bytes (and their stored content type), or the storage error's message, and which
  key answered."""

  data: bytes | None
  error: str | None = None
  resolved_path: str | None = None
  content_type: str = ""


@dataclass(frozen=True, slots=True)
class DocumentObjectDownload(StoredObject):
  """StoredObject plus `errors`: every candidate key's storage error, in order, in storage-js's shape (`message`, and
  `status` / `statusCode` when storage answered). A caller that concludes the object is gone (the integrity check)
  needs every key to have answered "not found", not only the first."""

  errors: tuple[dict[str, Any], ...] = ()


# The S3 error codes the documents bucket reports ("An error occurred (<Code>) when calling ..."), as the HTTP status
# Supabase Storage answered them with; a code not here is no answer about the object (no status).
_S3_ERROR_CODE = re.compile(r"An error occurred \(([^)]+)\)")
_S3_STATUS_BY_CODE = {
  "NoSuchKey": 404,
  "NotFound": 404,
  "404": 404,
  "NoSuchBucket": 404,
  "InvalidKey": 400,
  "KeyTooLongError": 400,
  "AccessDenied": 403,
  "AllAccessDisabled": 403,
  "Forbidden": 403,
  "403": 403,
  "InvalidAccessKeyId": 401,
  "SignatureDoesNotMatch": 401,
  "ExpiredToken": 401,
  "RequestTimeout": 408,
  "SlowDown": 503,
  "ServiceUnavailable": 503,
  "503": 503,
  "InternalError": 500,
  "500": 500,
}


def storage_error_shape(message: str | None) -> dict[str, Any]:
  """The storage-js error a documents-bucket error message stands for: a StorageApiError (HTTP status, Storage's
  statusCode) when storage answered, a StorageUnknownError (no status) when it did not."""
  if not message:
    return {"message": "download returned no data"}
  if message == bucket_module.NOT_FOUND_MESSAGE:
    return {"message": message, "status": 400, "statusCode": "404"}
  if message == KEY_OUTSIDE_COMPANY:
    return {"message": message, "status": 403}
  code = _S3_ERROR_CODE.search(message)
  if code is None:
    return {"message": message}
  status = _S3_STATUS_BY_CODE.get(code.group(1))
  if status is None:
    return {"message": message, "statusCode": code.group(1)}
  return {"message": message, "status": status, "statusCode": "InvalidKey" if status == 400 else str(status)}


async def download_document_object(storage_path: str, company_id: UUID | str | None) -> DocumentObjectDownload:
  """The object at the stored pointer, else at its company-scoped copy. When
  every candidate fails, the FIRST error, and `errors` holds every candidate's; a key outside the company is not
  fetched at all and answers the 403."""
  candidates = document_storage_path_candidates(storage_path, company_id)
  if not candidates:
    return DocumentObjectDownload(None, KEY_OUTSIDE_COMPANY, errors=(storage_error_shape(KEY_OUTSIDE_COMPANY),))
  store = bucket_module.documents_bucket()
  errors: list[str] = []
  for candidate in candidates:
    blob, error = await store.download(candidate)
    if error is None and blob is not None:
      return DocumentObjectDownload(blob.data, None, candidate, blob.type)
    errors.append(error or "download returned no data")
  return DocumentObjectDownload(None, errors[0], None, errors=tuple(storage_error_shape(e) for e in errors))


def is_company_folder_object(bucket: str, storage_path: str, company_id: UUID | str) -> bool:
  """A row that names its file by bucket and key names one in the company's own folder of the documents bucket: the
  only place such rows (the reconciliation attachments) keep their files (guard_reconciliation_attachment_storage_path)."""
  return bucket == DOCUMENTS_BUCKET and is_company_folder_document_key(storage_path, company_id)


async def download_company_folder_object(bucket: str, storage_path: str, company_id: UUID | str) -> DocumentObjectDownload:
  """The object a row names by bucket and key, for rows whose files only ever live in the company's own folder: any
  other bucket, a legacy key or a key outside the company answers the 403 and nothing is fetched."""
  if not is_company_folder_object(bucket, storage_path, company_id):
    return DocumentObjectDownload(None, KEY_OUTSIDE_COMPANY, errors=(storage_error_shape(KEY_OUTSIDE_COMPANY),))
  return await download_document_object(storage_path, company_id)


async def sign_document_object(storage_path: str, company_id: UUID | str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """A signed URL only for a key inside the company, else (None, the 403 refusal)."""
  if not is_document_key_of_company(storage_path, company_id):
    return None, KEY_OUTSIDE_COMPANY
  return await bucket_module.create_signed_url(bucket_module.documents_bucket(), storage_path, expires_in_seconds)
