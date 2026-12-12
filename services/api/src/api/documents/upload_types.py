"""The file types a document upload accepts, and how a browser-declared type is read (port of
src/lib/documents/upload-types.ts, ported early by documents.api.01). Pure on purpose: the server validation (the
document service) and the browser drop zones share the same list, so the picker can never offer a format the check
refuses (crm#268).

uploaded_file_base_name is src/lib/documents/upload-file-name.ts.
"""

from typing import Any

# Office, OpenDocument, RTF and CSV documents (agreements, minutes, statements arriving as files rather than PDFs).
OFFICE_DOCUMENT_TYPES: tuple[str, ...] = (
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "application/msword",
  "application/vnd.ms-excel",
  "application/vnd.ms-powerpoint",
  "application/vnd.oasis.opendocument.text",
  "application/vnd.oasis.opendocument.spreadsheet",
  "application/vnd.oasis.opendocument.presentation",
  "application/rtf",
  "text/rtf",
  "text/csv",
)

ALLOWED_DOCUMENT_TYPES: tuple[str, ...] = (
  "application/pdf",
  "image/jpeg",
  "image/png",
  "image/webp",
  # The iPhone default. Verified by its ISO-BMFF brand like any other image, read by the vision model after a
  # decode, served to the viewer as JPEG.
  "image/heic",
  "image/heif",
  *OFFICE_DOCUMENT_TYPES,
)

# The type a file extension implies, for what a browser leaves blank or generic: a HEIC arrives with no type or as
# application/octet-stream (prod, 2026-09-24), and office files often do too on machines without the app.
_EXTENSION_TYPES: dict[str, str] = {
  "pdf": "application/pdf",
  "jpg": "image/jpeg",
  "jpeg": "image/jpeg",
  "png": "image/png",
  "webp": "image/webp",
  "heic": "image/heic",
  "heif": "image/heif",
  "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "doc": "application/msword",
  "xls": "application/vnd.ms-excel",
  "ppt": "application/vnd.ms-powerpoint",
  "odt": "application/vnd.oasis.opendocument.text",
  "ods": "application/vnd.oasis.opendocument.spreadsheet",
  "odp": "application/vnd.oasis.opendocument.presentation",
  "rtf": "application/rtf",
  "csv": "text/csv",
}

# What browsers declare for a .csv besides text/csv: Windows maps the extension to Excel's type when Excel is
# installed, and some systems call it plain text. The declared type is corrected to text/csv.
_CSV_ALIASES = frozenset({"application/vnd.ms-excel", "text/plain", "application/csv", "text/x-csv", "text/comma-separated-values"})

# What the invoice inbox takes, and with it every flow that hands a receipt or an invoice to its extraction (Utlägg, a
# new supplier invoice's underlag): PDFs and photos, never office files. The inbox upload route checks this list
# (extensions/general/invoice-inbox/lib/upload-and-extract.ts).
INBOX_UPLOAD_TYPES: tuple[str, ...] = (
  "application/pdf",
  "image/jpeg",
  "image/png",
  "image/heic",
  "image/heif",
  "image/webp",
)

# Taken by every route, never offered in a file picker: when `accept` leaves HEIC out, iOS Safari transcodes a
# photo-library pick to JPEG, which every reader handles and which is smaller (DECISIONS.md 2026-08-13). A HEIC that is
# dropped, mailed or sent over WhatsApp is still taken and decoded.
_PICKER_HIDDEN_TYPES = frozenset({"image/heic", "image/heif"})


def _picker_accept(types: tuple[str, ...]) -> str:
  """The `accept` attribute that offers exactly the extensions of `types`, minus the picker-hidden ones."""
  return ",".join(f".{ext}" for ext, kind in _EXTENSION_TYPES.items() if kind in types and kind not in _PICKER_HIDDEN_TYPES)


# The input `accept` attribute for every picker whose file is stored as a document (POST /api/documents, a new
# version, reconciliation and import underlag): it offers only what ALLOWED_DOCUMENT_TYPES takes.
DOCUMENT_UPLOAD_ACCEPT = _picker_accept(ALLOWED_DOCUMENT_TYPES)

# The input `accept` attribute for every picker whose file goes to the inbox upload.
INBOX_UPLOAD_ACCEPT = _picker_accept(INBOX_UPLOAD_TYPES)


def is_allowed_inbox_file(file: dict[str, Any]) -> bool:
  """True when the inbox upload route would take this file's declared type. `file`: {type}."""
  return (file.get("type") or "") in INBOX_UPLOAD_TYPES


def _js_lower(value: str) -> str:
  return value.lower()


def _extension_of(name: str | None) -> str:
  lower = _js_lower(name or "")
  dot = lower.rfind(".")
  return lower[dot + 1 :] if dot >= 0 else ""


def declared_document_type(file: dict[str, Any]) -> str:
  """The declared type, or the one the file extension implies when the browser declared none, only the generic one,
  or a known alias of CSV. `file`: {name, type}."""
  ext = _extension_of(file.get("name"))
  declared = file.get("type")
  if ext == "csv" and (not declared or declared == "application/octet-stream" or declared in _CSV_ALIASES):
    return "text/csv"
  if declared and declared != "application/octet-stream":
    return declared
  return _EXTENSION_TYPES.get(ext) or (declared if declared is not None else "")


def is_allowed_document_file(file: dict[str, Any]) -> bool:
  """True when an upload of this file would pass the type allowlist."""
  return declared_document_type(file) in ALLOWED_DOCUMENT_TYPES


def uploaded_file_base_name(name: str) -> str:
  """The name of an uploaded file as the user saw it: the last path segment of whatever the browser wrote into the
  multipart `filename` parameter (Chrome writes `webkitRelativePath` for files from a folder selection). Both
  separators are stripped; nothing else is normalized, so the voucher-ref parser sees the name exactly as the
  exporting system wrote it."""
  cut = max(name.rfind("/"), name.rfind("\\"))
  return name if cut == -1 else name[cut + 1 :]
