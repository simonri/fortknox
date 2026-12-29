"""What BankID signing takes: one PDF of at most SIGNING_MAX_DOCUMENT_BYTES (port of src/lib/signing/signable-file.ts). The server reads a
stored document through it (load_signable_document); the web app refuses a picked file by its own copy before anything is uploaded."""

from typing import Any, Final, Literal

from api.documents.upload_types import declared_document_type
from api.signing.types import SIGNING_MAX_DOCUMENT_BYTES

SIGNABLE_MIME_TYPE: Final = "application/pdf"
# The file picker's `accept`: the extension first, the type for pickers that filter on it.
SIGNABLE_FILE_ACCEPT: Final = f".pdf,{SIGNABLE_MIME_TYPE}"

type SignableFileRefusal = Literal["not_pdf", "too_large"]


def is_signable_mime_type(mime_type: str | None) -> bool:
  """Whether a document of this stored type can be sent for signing."""
  return mime_type == SIGNABLE_MIME_TYPE


def signable_file_refusal(file: dict[str, Any]) -> SignableFileRefusal | None:
  """Why a picked file ({name, type, size}) cannot be sent for signing, or None when it can. The type is read as the archive reads it (the
  declared one, or the one the extension implies when none was declared); the bytes are verified by the upload itself."""
  if not is_signable_mime_type(declared_document_type(file)):
    return "not_pdf"
  return "too_large" if file["size"] > SIGNING_MAX_DOCUMENT_BYTES else None
