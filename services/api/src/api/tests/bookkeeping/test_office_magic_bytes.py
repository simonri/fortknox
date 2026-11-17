"""Port of src/lib/core/documents/__tests__/office-magic-bytes.test.ts (4 cases) against api.bookkeeping.document_content.

ALLOWED_DOCUMENT_TYPES is documents' (upload-types.ts), a value stub in api.documents.service pinned by the parity test.
"""

import re

from api.bookkeeping.document_content import resolve_stored_mime_type, validate_document_file, validate_document_magic_bytes
from api.documents.service import ALLOWED_DOCUMENT_TYPES

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ODT = "application/vnd.oasis.opendocument.text"
OLE = bytes([0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1])


def zip_(*entries: str) -> bytes:
  """A ZIP local-file header followed by the manifest names the validator looks for."""
  return bytes([0x50, 0x4B, 0x03, 0x04]) + " ".join(entries).encode("latin-1")


def latin1(s: str) -> bytes:
  return s.encode("latin-1")


def matches(value: str | None, pattern: str) -> bool:
  return value is not None and re.search(pattern, value) is not None


class TestOfficeUploads:
  def test_are_on_the_allowlist(self) -> None:
    assert validate_document_file({"size": 10, "type": DOCX}) is None
    assert validate_document_file({"size": 10, "type": "text/csv"}) is None
    assert ODT in ALLOWED_DOCUMENT_TYPES

  def test_accepts_a_zip_only_when_its_manifest_names_the_declared_office_type(self) -> None:
    assert validate_document_magic_bytes(zip_("[Content_Types].xml", "word/document.xml"), DOCX) is None
    assert validate_document_magic_bytes(zip_("[Content_Types].xml", "xl/workbook.xml"), XLSX) is None
    assert matches(validate_document_magic_bytes(zip_("[Content_Types].xml", "xl/workbook.xml"), DOCX), "matchar inte")
    assert validate_document_magic_bytes(zip_("mimetype" + ODT), ODT) is None
    assert matches(validate_document_magic_bytes(zip_("random.txt"), ODT), "matchar inte")
    assert matches(validate_document_magic_bytes(zip_("[Content_Types].xml", "word/document.xml"), "application/pdf"), "matchar inte")

  def test_accepts_legacy_ole_rtf_and_csv_by_their_own_shape(self) -> None:
    assert validate_document_magic_bytes(OLE, "application/msword") is None
    assert matches(validate_document_magic_bytes(OLE, "application/pdf"), "matchar inte")
    assert validate_document_magic_bytes(latin1("{\\rtf1\\ansi Hej}"), "application/rtf") is None
    assert validate_document_magic_bytes(latin1("datum;belopp\n2026-01-01;100"), "text/csv") is None
    assert matches(validate_document_magic_bytes(latin1("not a csv at all"), "text/csv"), "CSV")

  def test_stores_the_declared_office_type_not_the_container_type(self) -> None:
    assert resolve_stored_mime_type(zip_("[Content_Types].xml", "word/document.xml"), DOCX) == DOCX
    assert resolve_stored_mime_type(latin1("a;b\n1;2"), "text/csv") == "text/csv"
    assert resolve_stored_mime_type(latin1("%PDF-1.4"), "application/pdf") == "application/pdf"
