"""The pure half of the document service (port of src/lib/core/documents/document-service.ts, in part): storage key
layout, the upload checks (size, type, magic bytes), the stored mime type, the SHA-256 and the deterministic document
id. The database and storage half is document_service.py.
"""

import hashlib
import json
import re
from typing import Any

from api.common.invariants.uuid import is_uuid
from api.documents.service import ALLOWED_DOCUMENT_TYPES

# ── Storage key layout ──────────────────────────────────────────────────────────────────────────────────────────────
#
# NEW (company-scoped, written since 20260726092000):  documents/{companyId}/{userId}/{timestamp}_{filename}
# LEGACY (uploader-scoped, written before):           documents/{userId}/{timestamp}_{filename}
# Which stored key is followed, and how a legacy key finds its company-scoped copy, is storage_key.py: read, sign and remove
# a row's object through it, never through the stored pointer alone.

DOCUMENTS_BUCKET = "documents"
DOCUMENTS_PATH_ROOT = "documents"
SIGNED_DOCUMENT_UPLOAD_TTL_MS = 2 * 60 * 60 * 1000
PENDING_DOCUMENT_UPLOAD_RETENTION_MS = 24 * 60 * 60 * 1000
PENDING_DOCUMENT_UPLOAD_CLEANUP_LIMIT = 100

MAX_DOCUMENT_SIZE = 10 * 1024 * 1024  # 10 MB


def _utf16_units(ch: str) -> int:
  return 2 if ord(ch) > 0xFFFF else 1


def _replace_units(value: str, keep: re.Pattern[str]) -> str:
  """`value.replace(/[^...]/g, '_')` over UTF-16 code units: a character outside the BMP is two units, so two `_`."""
  return "".join(ch if keep.fullmatch(ch) else "_" * _utf16_units(ch) for ch in value)


_BASE_KEEP = re.compile(r"[a-zA-Z0-9._-]")
_EXT_KEEP = re.compile(r"[a-zA-Z0-9.]")


def sanitize_file_name(name: str) -> str:
  """A filename safe for a storage key: everything but ASCII letters, digits, dot, underscore and dash becomes `_`,
  runs of `_` collapse, one leading and one trailing `_` go, the base is cut to 100 characters ('file' when empty)."""
  dot_index = name.rfind(".")
  ext = name[dot_index:] if dot_index > 0 else ""
  base = name[:dot_index] if dot_index > 0 else name
  sanitized_base = re.sub(r"_+", "_", _replace_units(base, _BASE_KEEP))
  sanitized_base = re.sub(r"^_|_\Z", "", sanitized_base)[:100] or "file"
  return sanitized_base + _replace_units(ext, _EXT_KEEP)


def build_document_storage_path(company_id: str, user_id: str, file_name: str, timestamp: int) -> str:
  """A company-scoped key for a new upload (`timestamp`: Date.now() in milliseconds)."""
  return f"{DOCUMENTS_PATH_ROOT}/{company_id}/{user_id}/{timestamp}_{sanitize_file_name(file_name)}"


class DocumentServiceError(Exception):
  """An Error the TS threw with a registry `code` (Object.assign(new Error(message), { code })), and for a
  magic-byte refusal the Swedish sentence as `message_sv`."""

  def __init__(self, message: str, code: str | None = None, message_sv: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    if code is not None:
      self.code = code
    if message_sv is not None:
      self.message_sv = message_sv


def document_upload_not_found() -> DocumentServiceError:
  """Coded so REST callers answer 404 with the registry copy: the PUT never landed, the reservation outlived its TTL,
  or the upload id names no upload at all."""
  return DocumentServiceError("Document upload was not found or has expired. Create a new upload URL and try again.", code="DOCUMENT_UPLOAD_NOT_FOUND")


def _issued_upload_id(upload_id: str) -> str:
  """The upload id of a signed upload, as part of its storage key: only the form the server issues (a UUID) names one."""
  if not is_uuid(upload_id):
    raise document_upload_not_found()
  return upload_id


def build_pending_document_storage_path(company_id: str, user_id: str, upload_id: str, file_name: str) -> str:
  """The temporary key targeted by a signed, model-free upload."""
  return f"{DOCUMENTS_PATH_ROOT}/{company_id}/{user_id}/pending/{_issued_upload_id(upload_id)}_{sanitize_file_name(file_name)}"


def build_reserved_document_storage_path(company_id: str, user_id: str, upload_id: str, file_name: str) -> str:
  """The permanent WORM key for a completed signed upload."""
  return f"{DOCUMENTS_PATH_ROOT}/{company_id}/{user_id}/{_issued_upload_id(upload_id)}_{sanitize_file_name(file_name)}"


# ── Upload checks ───────────────────────────────────────────────────────────────────────────────────────────────────


def validate_document_file(file: dict[str, Any]) -> str | None:
  """The Swedish refusal for an empty, oversized or disallowed file ({size, type}), else None."""
  if file.get("size") == 0:
    return "Filen är tom"
  if file["size"] > MAX_DOCUMENT_SIZE:
    return f"Filen är för stor (max {MAX_DOCUMENT_SIZE // 1024 // 1024} MB)"
  declared = file.get("type")
  if not declared or declared not in ALLOWED_DOCUMENT_TYPES:
    return "Otillåten filtyp. Tillåtna: PDF, JPG, PNG, WebP, HEIC, Word, Excel, PowerPoint, OpenDocument, RTF, CSV."
  return None


# ISO-BMFF ftyp brands for still images: the HEVC-coded variants read as image/heic, the codec-agnostic MIAF brands as
# image/heif. iOS labels the same capture with either declared type, so the two families are interchangeable.
HEIC_BRANDS = frozenset({"heic", "heix", "heim", "heis", "hevc", "hevx", "hevm", "hevs"})
HEIF_BRANDS = frozenset({"mif1", "msf1"})
HEIC_FAMILY = frozenset({"image/heic", "image/heif"})
RECEIPT_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})

OOXML_TYPES = frozenset(
  {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  }
)
ODF_TYPES = frozenset(
  {"application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet", "application/vnd.oasis.opendocument.presentation"}
)
OLE_TYPES = frozenset({"application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint"})
RTF_TYPES = frozenset({"application/rtf", "text/rtf"})


def detect_file_magic(data: bytes) -> str | None:
  """The file's actual format from its first bytes (PNG, ZIP, OLE, RTF, JPEG, WebP, HEIC/HEIF, PDF with up to 1 KB of
  preamble), or None. Fixed-position image signatures win over a PDF marker embedded in image metadata."""
  b = data
  n = len(b)
  if n < 4:
    return None
  if b[0] == 0x89 and b[1] == 0x50 and b[2] == 0x4E and b[3] == 0x47:
    return "image/png"
  if b[0] == 0x50 and b[1] == 0x4B and b[2] == 0x03 and b[3] == 0x04:
    return "application/zip"
  if b[0] == 0xD0 and b[1] == 0xCF and b[2] == 0x11 and b[3] == 0xE0:
    return "application/x-ole-storage"
  # bytes[4] of a 4-byte buffer is undefined in JS: never 0x66.
  if b[0] == 0x7B and b[1] == 0x5C and b[2] == 0x72 and b[3] == 0x74 and n > 4 and b[4] == 0x66:
    return "application/rtf"
  if b[0] == 0xFF and b[1] == 0xD8 and b[2] == 0xFF:
    return "image/jpeg"
  if n >= 12 and b[0:4] == b"RIFF" and b[8:12] == b"WEBP":
    return "image/webp"
  if n >= 12 and b[4:8] == b"ftyp":
    brand = b[8:12].decode("latin-1")
    if brand in HEIC_BRANDS:
      return "image/heic"
    if brand in HEIF_BRANDS:
      return "image/heif"
  pdf_scan_end = min(n - 5, 1024)
  for i in range(pdf_scan_end + 1):
    if b[i] == 0x25 and b[i + 1] == 0x50 and b[i + 2] == 0x44 and b[i + 3] == 0x46 and b[i + 4] == 0x2D:
      return "application/pdf"
  return None


def _zip_matches_declared_type(data: bytes, declared: str) -> bool:
  """A ZIP that is really the declared Office document: OOXML carries "[Content_Types].xml" and a top-level word/,
  xl/ or ppt/ folder; ODF starts with an uncompressed "mimetype" entry naming the type. First 64 KB only."""
  head = data[:65536].decode("latin-1")
  if declared in ODF_TYPES:
    return ("mimetype" + declared) in head
  if declared not in OOXML_TYPES or "[Content_Types].xml" not in head:
    return False
  if "wordprocessingml" in declared:
    return "word/" in head
  if "spreadsheetml" in declared:
    return "xl/" in head
  return "ppt/" in head


def _utf8(data: bytes) -> str:
  """Buffer#toString('utf8'): invalid sequences become U+FFFD."""
  return data.decode("utf-8", "replace")


def _looks_like_csv(data: bytes) -> bool:
  """CSV has no signature: text without NUL bytes, with a separator on the first line."""
  head = _utf8(data[:4096])
  if "\u0000" in head:
    return False
  first_line = re.split(r"\r?\n", head, maxsplit=1)[0]
  return re.search(r"[,;\t]", first_line) is not None


# JS `\s` (Unicode white space and line terminators) plus the BOM.
_LEADING_JS_SPACE = re.compile("^[\t\n\v\f\r                  　﻿]+")


def _bom_offset(data: bytes) -> int:
  return 3 if data[:3] == b"\xef\xbb\xbf" else 0


def _looks_like_xhtml(data: bytes) -> bool:
  """An XML declaration, an HTML doctype or an <html> root after an optional BOM and leading white space."""
  offset = _bom_offset(data)
  head = _LEADING_JS_SPACE.sub("", _utf8(data[offset : offset + 256]), count=1).lower()
  return head.startswith(("<?xml", "<!doctype html", "<html"))


def _looks_like_xml(data: bytes) -> bool:
  """UBL and other XML: an XML declaration or an element root after an optional BOM."""
  offset = _bom_offset(data)
  head = _LEADING_JS_SPACE.sub("", _utf8(data[offset : offset + 256]), count=1)
  return head.startswith("<?xml") or re.match(r"<[A-Za-z_]", head) is not None


def _no_constant(name: str) -> Any:
  raise ValueError(name)


def _looks_like_json(data: bytes) -> bool:
  """JSON with an object or array root (JSON.parse: NaN and Infinity are not JSON)."""
  offset = _bom_offset(data)
  try:
    parsed = json.loads(_utf8(data[offset:]), parse_constant=_no_constant)
  except ValueError:
    return False
  return isinstance(parsed, dict | list)


def same_stored_mime_type(stored: str | None, declared: str, allow_image_type_mismatch: bool = False) -> bool:
  """True when a stored (validated) type and a declared type name the same content."""
  if stored == declared:
    return True
  if stored is None:
    return False
  return (stored in HEIC_FAMILY and declared in HEIC_FAMILY) or (
    allow_image_type_mismatch and stored in RECEIPT_IMAGE_TYPES and declared in RECEIPT_IMAGE_TYPES
  )


_CORRUPT_BINARY = (
  "Filen verkar vara skadad eller inte en riktig binärfil: vid uppladdning via API, kontrollera att file_content_base64 är base64-kodade råbytes, "
  + "inte en textrepresentation."
)


def validate_document_magic_bytes(data: bytes, declared_mime_type: str, *, allow_image_type_mismatch: bool = False) -> str | None:
  """The Swedish refusal when the bytes are not a file of the declared type, else None. Archive ingestion opts into
  accepting mislabeled JPEG/PNG/WebP (and persists the detected type); other callers stay strict."""
  if declared_mime_type == "application/xhtml+xml":
    if _looks_like_xhtml(data):
      return None
    return f"Filinnehållet kunde inte verifieras som {declared_mime_type}. Filen verkar inte vara ett XHTML/XML-dokument."
  if declared_mime_type in ("application/xml", "text/xml"):
    if _looks_like_xml(data):
      return None
    return f"Filinnehållet kunde inte verifieras som {declared_mime_type}. Filen verkar inte vara ett XML-dokument."
  if declared_mime_type == "text/html":
    if _looks_like_xhtml(data):
      return None
    return f"Filinnehållet kunde inte verifieras som {declared_mime_type}. Filen verkar inte vara ett HTML-dokument."
  if declared_mime_type == "application/json":
    if _looks_like_json(data):
      return None
    return f"Filinnehållet kunde inte verifieras som {declared_mime_type}. Filen verkar inte vara ett giltigt JSON-dokument."
  if declared_mime_type == "text/csv":
    if _looks_like_csv(data):
      return None
    return f"Filinnehållet kunde inte verifieras som {declared_mime_type}. Filen verkar inte vara en CSV-fil."
  detected = detect_file_magic(data)
  if detected == "application/zip":
    # A plain archive declared as one: the signing evidence package. User doors never declare it: application/zip is
    # not in ALLOWED_DOCUMENT_TYPES, which validate_document_file checks first.
    if declared_mime_type == "application/zip":
      return None
    if _zip_matches_declared_type(data, declared_mime_type):
      return None
    return f"Filinnehållet matchar inte den angivna filtypen (förväntade {declared_mime_type}, hittade ett ZIP-arkiv utan det formatets innehåll)."
  if detected == "application/x-ole-storage":
    if declared_mime_type in OLE_TYPES:
      return None
    return f"Filinnehållet matchar inte den angivna filtypen (förväntade {declared_mime_type}, hittade ett äldre Office-dokument)."
  if detected == "application/rtf":
    if declared_mime_type in RTF_TYPES:
      return None
    return f"Filinnehållet matchar inte den angivna filtypen (förväntade {declared_mime_type}, hittade RTF)."
  if not detected:
    return f"Filinnehållet kunde inte verifieras som {declared_mime_type}. {_CORRUPT_BINARY}"
  if not same_stored_mime_type(detected, declared_mime_type, allow_image_type_mismatch):
    return f"Filinnehållet matchar inte den angivna filtypen (förväntade {declared_mime_type}, hittade {detected})."
  return None


# Declared types checked by content shape rather than by signature: once the shape check passed, the declared type
# is the only type there is.
SHAPE_CHECKED_TYPES = frozenset({"application/xhtml+xml", "application/xml", "text/xml", "text/html", "application/json"})


def resolve_stored_mime_type(data: bytes, declared_mime_type: str | None) -> str | None:
  """The mime type to persist and stamp on the object: what the bytes are, never what the client declared. Call after
  validate_document_magic_bytes accepted the bytes for `declared_mime_type`. Binary formats take the sniffed type; the
  shape-checked text formats and the Office containers keep their (already verified) declared type; with no
  declared type the sniffed type, else None (served opaque)."""
  if declared_mime_type and declared_mime_type in SHAPE_CHECKED_TYPES:
    return declared_mime_type
  if declared_mime_type and (
    declared_mime_type in OOXML_TYPES
    or declared_mime_type in ODF_TYPES
    or declared_mime_type in OLE_TYPES
    or declared_mime_type in RTF_TYPES
    or declared_mime_type == "text/csv"
  ):
    return declared_mime_type
  return detect_file_magic(data)


def compute_sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _text_encode(value: str) -> bytes:
  """TextEncoder#encode: UTF-8 with lone surrogates as U+FFFD."""
  return _LONE_SURROGATE.sub("�", value).encode("utf-8")


def deterministic_document_id(company_id: str, idempotency_key: str, sha256_hash: str) -> str:
  """The row id of an idempotent upload: a UUIDv5-shaped digest of (company, key, content), so the primary key is the
  atomic claim and concurrent requests converge. Persisted: it must stay byte for byte the TS's."""
  digest = bytearray(hashlib.sha256(_text_encode(f"{company_id}\u0000{idempotency_key}\u0000{sha256_hash}")).digest()[:16])
  digest[6] = (digest[6] & 0x0F) | 0x50
  digest[8] = (digest[8] & 0x3F) | 0x80
  h = digest.hex()
  return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def is_archived_for_own_journal_entry(company_id: str, row: dict[str, Any]) -> bool:
  """True when upload_document archived this row with idempotency_key = its own journal_entry_id (the provider
  underlag import and the underlag wizard), so a re-run recognises its own earlier files."""
  if not row.get("journal_entry_id"):
    return False
  return str(row["id"]) == deterministic_document_id(company_id, str(row["journal_entry_id"]), row["sha256_hash"])
