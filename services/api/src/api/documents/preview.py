"""What the inline viewer shows for a photo (port of src/lib/documents/preview.ts, ported early by documents.api.01).

An iPhone HEIC was decoded on every view (5.5 s, no cache) and sent at full resolution (3.4 MB), and ordinary photos
went out at up to 5 MB, so opening a receipt in Dokument was slow. The viewer now gets a JPEG of at most
IMAGE_MAX_DIMENSION on the long edge, made once per document and kept in the documents bucket under previews/, a
prefix no member reaches (members read documents/{companyId}/...); only the server writes and reads it. The original
file is never touched: "open in a new tab" still serves it.

sharp becomes Pillow (npm_deps.csv): EXIF rotation, a Lanczos fit inside the box without enlarging, JPEG at quality
82. Pillow has no mozjpeg encoder, so the bytes differ from sharp's; the picture, its size and its quality setting are
the same (DECISIONS, documents.api.01).
"""

import io
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypedDict

import anyio
from PIL import Image, ImageOps

from api.bookkeeping import service as bookkeeping
from api.common.logger import create_logger
from api.documents.read import image
from api.money import js_math_round

log = create_logger("documents/preview")

PREVIEW_VERSION = "v1"
# A JPEG, PNG or WebP this small is served as it is: resizing would save little.
PREVIEW_MIN_BYTES = 1_000_000
_RESIZABLE = frozenset({"image/jpeg", "image/png", "image/webp"})
_JPEG_QUALITY = 82


def preview_path(company_id: str, document_id: str) -> str:
  return f"previews/{company_id}/{document_id}-{PREVIEW_VERSION}.jpg"


def _is_heic(mime: str) -> bool:
  return mime in image.HEIC_MIME_TYPES


def needs_preview(mime: str, size_bytes: int | None) -> bool:
  """Whether the viewer gets a preview instead of the file: every HEIC, and a photo large enough to be worth
  shrinking. A row without a recorded size is served as it is, as before."""
  if _is_heic(mime):
    return True
  return mime in _RESIZABLE and size_bytes is not None and size_bytes > PREVIEW_MIN_BYTES


def _fit_inside(width: int, height: int, box: int) -> tuple[int, int]:
  """sharp's `fit: 'inside'` with `withoutEnlargement`: the long edge to the box, the other edge rounded half up, never
  larger than the original."""
  if width <= box and height <= box:
    return width, height
  if width >= height:
    return box, max(1, int(js_math_round(height * box / width)))
  return max(1, int(js_math_round(width * box / height))), box


def _render_preview(data: bytes) -> bytes:
  with Image.open(io.BytesIO(data)) as opened:
    upright = ImageOps.exif_transpose(opened)
    size = _fit_inside(upright.width, upright.height, image.IMAGE_MAX_DIMENSION)
    fitted = upright.resize(size, Image.Resampling.LANCZOS) if size != upright.size else upright
    if fitted.mode in ("RGBA", "LA", "PA") or (fitted.mode == "P" and "transparency" in fitted.info):
      # A JPEG has no alpha: sharp flattens onto black, its default background.
      rgba = fitted.convert("RGBA")
      flat = Image.new("RGB", rgba.size, (0, 0, 0))
      flat.paste(rgba, mask=rgba.getchannel("A"))
      fitted = flat
    out = io.BytesIO()
    fitted.convert("RGB").save(out, format="JPEG", quality=_JPEG_QUALITY)
    return out.getvalue()


async def make_preview(data: bytes, mime: str) -> bytes:
  """A JPEG no larger than IMAGE_MAX_DIMENSION on the long edge, turned upright from its EXIF orientation."""
  # The prebuilt sharp had no HEVC decoder, so a HEIC goes through the HEIC decoder first.
  source = await image.decode_heic_to_jpeg(data) if _is_heic(mime) else data
  return await anyio.to_thread.run_sync(_render_preview, source)


class PreviewDocument(TypedDict):
  id: str
  company_id: str
  mime: str
  storage_path: str


@dataclass(frozen=True, slots=True)
class DocumentsBucket:
  """`service.storage.from('documents')`: `download(path)` gives the bytes or the storage error (StoredObject),
  `upload(path, bytes, content_type)` with upsert gives None or the storage error's message."""

  download: Callable[[str], Awaitable[bookkeeping.StoredObject]]
  upload: Callable[[str, bytes, str], Awaitable[str | None]]


def documents_bucket() -> DocumentsBucket:
  """The documents bucket over bookkeeping's storage layer (document-service.ts decides its S3 form)."""

  async def download(path: str) -> bookkeeping.StoredObject:
    return await bookkeeping.download_documents_bucket_object(path)

  async def upload(path: str, data: bytes, content_type: str) -> str | None:
    return await bookkeeping.upload_documents_bucket_object(path, data, content_type, upsert=True)

  return DocumentsBucket(download=download, upload=upload)


async def _download_original(bucket: DocumentsBucket, storage_path: str, company_id: str) -> bytes | None:
  """storage-key.ts downloadDocumentObject over this bucket (the TS ran it on the same storage client): the object at
  the stored pointer, else at its company-scoped copy; nothing for a key outside the company, which is never read."""
  for candidate in bookkeeping.document_storage_path_candidates_of_company(storage_path, company_id):
    stored = await bucket.download(candidate)
    if stored.error is None and stored.data is not None:
      return stored.data
  return None


async def ensure_preview(bucket: DocumentsBucket | None, doc: PreviewDocument | dict[str, Any], original: bytes | None = None) -> bytes | None:
  """The preview for a document: the kept one when it exists, otherwise made from the original (given, or
  downloaded) and kept for next time. None when it cannot be made; the caller then serves the original. Never
  raises."""
  path = preview_path(doc["company_id"], doc["id"])
  # No storage (a test double, a stripped-down deployment) gets no preview, not an error.
  if bucket is None:
    return None
  try:
    kept = await bucket.download(path)
    if kept.data is not None and kept.error is None:
      return kept.data
  except Exception:
    # Not kept yet (or a storage hiccup): make it.
    pass
  try:
    data = original
    if data is None:
      # The original through the one door for a row's key: only a key inside the document's company is read.
      data = await _download_original(bucket, doc["storage_path"], doc["company_id"])
      if data is None:
        return None
    preview = await make_preview(data, doc["mime"])
    upload_error = await bucket.upload(path, preview, "image/jpeg")
    if upload_error is not None:
      log.warn("preview not kept", {"documentId": doc["id"], "reason": upload_error})
    return preview
  except Exception as err:
    log.warn("preview not made", {"documentId": doc["id"], "reason": str(err)})
    return None


async def kept_preview(bucket: DocumentsBucket | None, doc: dict[str, Any]) -> bytes | None:
  """The kept preview, or None when none was made yet. The reader uses it as the model's input for a photo: the same
  JPEG the viewer already built (at most IMAGE_MAX_DIMENSION, the model's size), so a HEIC is not decoded a second
  time when a person presses "Läs dokumentet". Never raises."""
  if bucket is None:
    return None
  try:
    stored = await bucket.download(preview_path(doc["company_id"], doc["id"]))
  except Exception:
    return None
  if stored.error is not None or stored.data is None:
    return None
  return stored.data
