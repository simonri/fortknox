"""The file of a multipart document upload, wherever its bytes travelled (port of
src/lib/core/documents/staged-upload.ts).

Accounted's platform rejected a request body over 4.5 MB before a route ran, so the browser sends a larger file straight
to storage first (POST /documents/uploads, then a PUT to the signed URL) and the multipart body carries only
`upload_id`, `file_name` and `mime_type` in place of `file`. This reads the staged object back and hands the route the
same file it would have received inline, so every check after it (size, type, magic bytes, period lock, linking) runs
exactly as for a small file. Nothing the browser says about the content is trusted: the route measures and validates the
bytes it gets here.

The key is rebuilt from the caller's own company and user, so an upload id can only ever reach the caller's own pending
prefix. The pending object is removed once read; a route that then refuses the file leaves nothing behind, and an
abandoned reservation is swept by the next create.
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from starlette.datastructures import UploadFile

from api.bookkeeping.document_content import build_pending_document_storage_path
from api.bookkeeping.document_service import bucket
from api.common.zod import _UUID_RE, js_trim  # the z.string().uuid() pattern


@dataclass(frozen=True, slots=True)
class UploadedFile:
  name: str
  content: bytes
  type: str


@dataclass(frozen=True, slots=True)
class UploadedFileResult:
  ok: bool
  file: UploadedFile | None = None
  code: Literal["DOC_UPLOAD_NO_FILE", "DOCUMENT_UPLOAD_NOT_FOUND"] | None = None


def _staged(form: Any) -> tuple[str, str, str] | None:
  """StagedUploadSchema: (upload_id, file_name, mime_type), None when the form names no valid staged upload."""
  upload_id, file_name, mime_type = form.get("upload_id"), form.get("file_name"), form.get("mime_type")
  if mime_type is None:
    mime_type = ""
  if not isinstance(upload_id, str) or not _UUID_RE.match(upload_id) or not isinstance(file_name, str) or not isinstance(mime_type, str):
    return None
  file_name, mime_type = js_trim(file_name), js_trim(mime_type)
  # Zod 4.6 measures strings in code points.
  if not 1 <= len(file_name) <= 255 or len(mime_type) > 120:
    return None
  return upload_id, file_name, mime_type


def _file_type(value: str) -> str:
  """The type a File carries: lower case, '' when a character is outside U+0020-U+007E."""
  return value.lower() if all(" " <= ch <= "~" for ch in value) else ""


async def read_uploaded_file(form: Any, company_id: UUID | str, user_id: UUID | str) -> UploadedFileResult:
  inline = form.get("file")
  if isinstance(inline, UploadFile):
    return UploadedFileResult(
      ok=True, file=UploadedFile(inline.filename or "", await inline.read(), _file_type("text/plain" if inline.content_type is None else inline.content_type))
    )

  staged = _staged(form)
  if staged is None:
    return UploadedFileResult(ok=False, code="DOC_UPLOAD_NO_FILE")
  upload_id, file_name, mime_type = staged

  store = bucket()
  pending_path = build_pending_document_storage_path(str(company_id), str(user_id), upload_id, file_name)
  blob, error = await store.download(pending_path)
  if error is not None or blob is None:
    return UploadedFileResult(ok=False, code="DOCUMENT_UPLOAD_NOT_FOUND")
  await store.remove([pending_path])
  return UploadedFileResult(ok=True, file=UploadedFile(file_name, blob.data, _file_type(mime_type)))
