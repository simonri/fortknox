"""The PDF a signing request covers, read from the archive (port of src/lib/signing/document.ts): the current version of a PDF in the
company's archive, at most SIGNING_MAX_DOCUMENT_BYTES, whose stored bytes still hash to the row's sha256_hash, and that opens without a
password (the signed copy is built from it)."""

import hashlib
from dataclasses import dataclass
from typing import Literal

import anyio
import pypdfium2
import pypdfium2.raw as pdfium_c
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import storage_key
from api.documents.read.pdf import _lock as pdfium_lock
from api.signing import repository
from api.signing.signable_file import is_signable_mime_type
from api.signing.types import SIGNING_MAX_DOCUMENT_BYTES


@dataclass(frozen=True, slots=True)
class SignableDocument:
  id: str
  company_id: str
  user_id: str
  file_name: str
  sha256_hash: str
  # Empty when only the row was read.
  bytes: bytes


type SignableDocumentRefusal = Literal["SIGNING_DOCUMENT_NOT_FOUND", "SIGNING_DOCUMENT_UNSUPPORTED", "SIGNING_DOCUMENT_CHANGED"]


def sha256_hex(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


async def download_document_bytes(storage_path: str, company_id: str) -> bytes | None:
  """The stored bytes of an archived document, or None when storage has none or the key is not inside the company (storage_key)."""
  return (await storage_key.download_document_object(storage_path, company_id)).data


def _page_count(data: bytes) -> int | None:
  # PDFium is not thread-safe: the document readers share the lock.
  with pdfium_lock:
    try:
      document = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError:
      return None
    try:
      # PDFium opens a file that only its owner password protects; the signed copy cannot be built from one.
      encrypted = pdfium_c.FPDF_GetSecurityHandlerRevision(document) != -1
      return None if encrypted else len(document)
    finally:
      document.close()


async def pdf_page_count(data: bytes) -> int | None:
  """Pages in a PDF, or None when it is unreadable or encrypted: the mail's document card then leaves the page count out."""
  return await anyio.to_thread.run_sync(_page_count, data)


async def opens_without_password(data: bytes) -> bool:
  """Whether the PDF opens without a password. Encrypted or unreadable: either way it cannot be signed as is."""
  return await pdf_page_count(data) is not None


async def load_signable_document(
  session: AsyncSession,
  company_id: str,
  document_id: str,
  *,
  require_current_version: bool = True,
  expected_sha256: str | None = None,
  check_bytes: bool = True,
) -> SignableDocument | SignableDocumentRefusal:
  """The document, or why it cannot be signed. A preview reads the row only (`check_bytes=False`); the bytes are checked when the request
  is made."""
  row = await repository.signable_document_row(session, company_id, document_id)
  if row is None:
    return "SIGNING_DOCUMENT_NOT_FOUND"
  if not is_signable_mime_type(row["mime_type"]) or (require_current_version and not row["is_current_version"]):
    return "SIGNING_DOCUMENT_UNSUPPORTED"
  if row["file_size_bytes"] is not None and row["file_size_bytes"] > SIGNING_MAX_DOCUMENT_BYTES:
    return "SIGNING_DOCUMENT_UNSUPPORTED"

  data = b""
  if check_bytes:
    stored = await download_document_bytes(row["storage_path"], row["company_id"])
    if stored is None:
      return "SIGNING_DOCUMENT_NOT_FOUND"
    if len(stored) > SIGNING_MAX_DOCUMENT_BYTES:
      return "SIGNING_DOCUMENT_UNSUPPORTED"
    digest = sha256_hex(stored)
    if digest != row["sha256_hash"] or (expected_sha256 and digest != expected_sha256):
      return "SIGNING_DOCUMENT_CHANGED"
    if not await opens_without_password(stored):
      return "SIGNING_DOCUMENT_UNSUPPORTED"
    data = stored
  return SignableDocument(row["id"], row["company_id"], row["user_id"], row["file_name"], row["sha256_hash"], data)
