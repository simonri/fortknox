"""Underlag on a reconciliation balansdag (port of src/lib/reconciliation/attachments.ts).

The bytes go to the company-scoped `documents` bucket (same validation and hashing as every other document in the
archive), the row to account_reconciliation_attachments. The policy layer over attachments_store.py: what may be
attached, where it lives, and that removal is a stamp, never a delete.

Storage keys start with `documents/<company_id>/`, the company-scoped layout the documents bucket uses. Reads for the
inline route and the archive go through the bucket after the row has authorized the caller.
"""

import re
from typing import Any, Literal, TypedDict
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.document_content import DOCUMENTS_BUCKET, compute_sha256, sanitize_file_name, validate_document_file, validate_document_magic_bytes
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_error import js_slice
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.documents.service import ALLOWED_DOCUMENT_TYPES
from api.reconciliation import attachments_store as store
from api.reconciliation.attachments_store import AttachmentRow
from api.reconciliation.schemas import ReconciliationAttachment, parse_account_key

log = create_logger("reconciliation/attachments")

MAX_ATTACHMENT_NOTE_LENGTH = 500

type AttachmentErrorCode = Literal["INVALID_ACCOUNT_KEY", "INVALID_DATE", "INVALID_FILE", "NOTE_TOO_LONG", "ALREADY_REMOVED"]


class ReconciliationAttachmentError(Exception):
  def __init__(self, message: str, code: AttachmentErrorCode) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.name = "ReconciliationAttachmentError"


_SLASHES = re.compile(r"[/\\]")
_CONTROL = re.compile(r"[\x00-\x1f]")


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def display_file_name(name: str) -> str:
  """The name the user sees in the list and gets on download: kept as uploaded (å, ä, ö, spaces and all), minus path
  separators and control characters. Never a storage key: see attachment_storage_path.
  `name.trim().replace(/[/\\\\]/g, '_').replace(/[\\u0000-\\u001f]/g, '')`, 'underlag' when empty, cut to 180
  UTF-16 units."""
  trimmed = _CONTROL.sub("", _SLASHES.sub("_", js_trim(name)))
  return js_slice(trimmed or "underlag", 180)


def attachment_storage_path(company_id: str | UUID, account_key: str, through_date: str, file_name: str, object_id: str | None = None) -> str:
  """`manual:2350` is a fine key but a poor path segment; keep the key readable without the colon. The file name goes
  through the archive's storage-key sanitiser: a key takes ASCII only."""
  key_segment = account_key.replace(":", "_", 1)
  return f"documents/{company_id}/reconciliation/{key_segment}/{through_date}/{object_id or uuid4()}_{sanitize_file_name(file_name)}"


def _js_date_parses(value: str) -> bool:
  """`!Number.isNaN(Date.parse(value))` for a string already shaped YYYY-MM-DD: V8 reads the ISO date-only form with
  month 01-12 and day 01-31 whatever the month (2026-02-30 is 2 March), and refuses anything else."""
  month, day = int(value[5:7]), int(value[8:10])
  return 1 <= month <= 12 and 1 <= day <= 31


def _assert_scope(account_key: str, through_date: str) -> None:
  if not parse_account_key(account_key):
    raise ReconciliationAttachmentError("Okänt konto.", "INVALID_ACCOUNT_KEY")
  if not is_iso_date_shaped(through_date) or not _js_date_parses(through_date):
    raise ReconciliationAttachmentError("Ogiltigt datum. Ange ÅÅÅÅ-MM-DD.", "INVALID_DATE")


async def list_attachments(
  session: AsyncSession, company_id: UUID | str, account_key: str, through_date: str, *, include_removed: bool = False
) -> list[ReconciliationAttachment]:
  _assert_scope(account_key, through_date)
  rows = await store.list_attachment_rows(session, company_id, account_key, through_date, include_removed=include_removed)
  return [store.to_public_attachment(r) for r in rows]


class AttachFile(TypedDict):
  name: str
  type: str
  size: int
  buffer: bytes


class AttachInput(TypedDict, total=False):
  through_date: str
  file: AttachFile
  note: str | None


async def attach_underlag(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, account_key: str, attach_input: AttachInput | dict[str, Any]
) -> ReconciliationAttachment:
  """Validate, hash, upload, record. The row is written after the object so a failed upload leaves nothing behind; a
  failed insert after a successful upload is logged with the key (the object is harmless: nothing points at it)."""
  _assert_scope(account_key, attach_input["through_date"])
  raw_note = attach_input.get("note")
  note = js_trim(raw_note) if raw_note and js_trim(raw_note) else None
  if note and _utf16_len(note) > MAX_ATTACHMENT_NOTE_LENGTH:
    raise ReconciliationAttachmentError("Noteringen är för lång.", "NOTE_TOO_LONG")
  file = attach_input["file"]
  size_error = validate_document_file({"size": file["size"], "type": file["type"]})
  if size_error:
    raise ReconciliationAttachmentError(size_error, "INVALID_FILE")
  if file["type"] not in ALLOWED_DOCUMENT_TYPES:
    raise ReconciliationAttachmentError("Filtypen stöds inte. Ladda upp PDF, JPEG, PNG eller WebP.", "INVALID_FILE")
  magic_error = validate_document_magic_bytes(file["buffer"], file["type"])
  if magic_error:
    raise ReconciliationAttachmentError(magic_error, "INVALID_FILE")

  sha256 = compute_sha256(file["buffer"])
  storage_path = attachment_storage_path(str(company_id), account_key, attach_input["through_date"], file["name"])

  upload_error = await bookkeeping.upload_documents_bucket_object(storage_path, file["buffer"], file["type"], upsert=False)
  if upload_error:
    raise Exception(f"Kunde inte ladda upp underlaget: {upload_error}")

  try:
    row = await store.insert_attachment_row(
      session,
      company_id,
      {
        "account_key": account_key,
        "through_date": attach_input["through_date"],
        "file_name": display_file_name(file["name"]),
        "mime_type": file["type"],
        "size_bytes": file["size"],
        "storage_bucket": DOCUMENTS_BUCKET,
        "storage_path": storage_path,
        "sha256": sha256,
        "note": note,
        "uploaded_by": str(user_id),
      },
    )
    return store.to_public_attachment(row)
  except Exception as err:
    log.error("attachment row insert failed after upload", err, {"companyId": str(company_id), "accountKey": account_key, "storagePath": storage_path})  # noqa: TRY400
    raise


async def remove_underlag(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  account_key: str,
  attachment_id: str,
  *,
  reason: str | None = None,
) -> ReconciliationAttachment | None:
  """Removal keeps the row and the object; the stamp says who and why. None when the id does not resolve."""
  if not parse_account_key(account_key):
    return None
  existing = await store.get_attachment_row(session, company_id, account_key, attachment_id)
  if not existing:
    return None
  if existing["removed_at"]:
    raise ReconciliationAttachmentError("Underlaget är redan borttaget.", "ALREADY_REMOVED")
  trimmed = js_trim(reason) if reason else None
  updated = await store.stamp_attachment_removed(session, company_id, attachment_id, removed_by=str(user_id), reason=trimmed or None)
  return store.to_public_attachment(updated) if updated else None


async def download_underlag(row: AttachmentRow | dict[str, Any], company_id: UUID | str) -> tuple[bytes | None, Exception | None]:
  """The bytes of one attachment, for the inline route and the archive. Takes the row (already authorized through the
  caller's company scope). Only a key in the company's own folder of the documents bucket is read, where
  attach_underlag puts it. `(blob, None)` or `(None, error)`."""
  if not bookkeeping.is_company_folder_object(row["storage_bucket"], row["storage_path"], company_id):
    return None, Exception("storage key is not inside the document company")
  stored = await bookkeeping.download_documents_bucket_object(row["storage_path"])
  if stored.error is not None or stored.data is None:
    return None, Exception(stored.error or "Download returned no data")
  return stored.data, None
