"""Port of the pure cases of src/lib/core/documents/__tests__/document-service.test.ts against
api.bookkeeping.document_content: the magic-byte describes (XHTML, HTML, JSON, PDF preamble, HEIC/HEIF), the storage
key layout helpers and resolveStoredMimeType (33 of the file's 92 cases; the rest, which touch the database and the
bucket, are test_document_service.py).
"""

import re

from api.bookkeeping.document_content import (
  build_document_storage_path,
  build_pending_document_storage_path,
  build_reserved_document_storage_path,
  company_scoped_document_path,
  detect_file_magic,
  document_storage_path_candidates,
  is_company_scoped_document_path,
  legacy_document_path,
  resolve_stored_mime_type,
  validate_document_magic_bytes,
)

BOM = "﻿"


def pdf_buffer(payload: str = "test") -> bytes:
  """A minimal valid PDF byte sequence (header + EOF): passes the magic-byte check."""
  return f"%PDF-1.4\n{payload}\n%%EOF\n".encode()


def buf(text: str, bom: bool = False) -> bytes:
  return ((BOM if bom else "") + text).encode()


def refused(value: str | None, pattern: str) -> bool:
  return value is not None and re.search(pattern, value) is not None


def iso_bmff(brand: str) -> bytes:
  """A 16-byte ftyp box whose major brand is `brand`."""
  data = bytearray(16)
  data[3] = 16
  data[4:8] = b"ftyp"
  data[8:12] = brand.encode()
  return bytes(data)


class TestXhtml:
  def test_accepts_content_starting_with_an_xml_declaration(self) -> None:
    xhtml = '<?xml version="1.0" encoding="UTF-8"?>\n<html xmlns="http://www.w3.org/1999/xhtml"></html>'
    assert validate_document_magic_bytes(buf(xhtml), "application/xhtml+xml") is None

  def test_accepts_content_starting_with_an_html_doctype_or_html_case_insensitively(self) -> None:
    assert validate_document_magic_bytes(buf("<!DOCTYPE html>\n<html></html>"), "application/xhtml+xml") is None
    assert validate_document_magic_bytes(buf("<!doctype HTML><html></html>"), "application/xhtml+xml") is None
    assert validate_document_magic_bytes(buf('<HTML xmlns="http://www.w3.org/1999/xhtml"></HTML>'), "application/xhtml+xml") is None

  def test_accepts_a_utf8_bom_and_leading_whitespace_before_the_marker(self) -> None:
    assert validate_document_magic_bytes(buf('\n  <?xml version="1.0"?><html></html>', True), "application/xhtml+xml") is None

  def test_rejects_content_that_is_not_xhtml_xml(self) -> None:
    assert refused(validate_document_magic_bytes(buf("just some text"), "application/xhtml+xml"), "kunde inte verifieras")
    assert refused(validate_document_magic_bytes(pdf_buffer(), "application/xhtml+xml"), "kunde inte verifieras")

  def test_does_not_loosen_validation_for_other_declared_types(self) -> None:
    assert refused(validate_document_magic_bytes(buf('<?xml version="1.0"?>'), "application/pdf"), "kunde inte verifieras")
    assert validate_document_magic_bytes(pdf_buffer(), "application/pdf") is None


class TestHtml:
  def test_accepts_a_full_html_document(self) -> None:
    assert validate_document_magic_bytes(buf("<!doctype html>\n<html><body>Faktura 123</body></html>"), "text/html") is None
    assert validate_document_magic_bytes(buf("<html><body>x</body></html>"), "text/html") is None

  def test_rejects_fragment_shaped_or_plain_text_content(self) -> None:
    assert refused(validate_document_magic_bytes(buf("<div>Faktura 123</div>"), "text/html"), "kunde inte verifieras")
    assert refused(validate_document_magic_bytes(buf("just some text"), "text/html"), "kunde inte verifieras")


class TestJson:
  def test_accepts_a_json_object(self) -> None:
    page = '{"transactions":[{"amount":"100.00"}],"continuation_key":null}'
    assert validate_document_magic_bytes(buf(page), "application/json") is None

  def test_accepts_a_json_array_leading_whitespace_and_a_utf8_bom(self) -> None:
    assert validate_document_magic_bytes(buf("[1, 2, 3]"), "application/json") is None
    assert validate_document_magic_bytes(buf('\n  {"a": 1}'), "application/json") is None
    assert validate_document_magic_bytes(buf('{"a": 1}', True), "application/json") is None

  def test_rejects_prose_placeholders_and_bare_json_scalars(self) -> None:
    for text in ("summary of the response", '"just a string"', "42", "null"):
      assert refused(validate_document_magic_bytes(buf(text), "application/json"), "kunde inte verifieras"), text

  def test_rejects_truncated_json(self) -> None:
    assert refused(validate_document_magic_bytes(buf('{"transactions": [{"amount":'), "application/json"), "kunde inte verifieras")

  def test_does_not_loosen_validation_for_other_declared_types(self) -> None:
    assert refused(validate_document_magic_bytes(buf('{"a": 1}'), "application/pdf"), "kunde inte verifieras")


def with_preamble(preamble: str) -> bytes:
  return preamble.encode() + pdf_buffer()


class TestPdfHeaderOffsetTolerance:
  def test_accepts_a_pdf_with_a_leading_newline(self) -> None:
    assert validate_document_magic_bytes(with_preamble("\n"), "application/pdf") is None

  def test_accepts_a_pdf_with_leading_whitespace_or_junk(self) -> None:
    assert validate_document_magic_bytes(with_preamble("   "), "application/pdf") is None
    assert validate_document_magic_bytes(with_preamble("\r\n\r\n<junk>"), "application/pdf") is None

  def test_accepts_a_pdf_with_a_utf8_bom(self) -> None:
    assert validate_document_magic_bytes(b"\xef\xbb\xbf" + pdf_buffer(), "application/pdf") is None

  def test_rejects_when_the_marker_appears_only_beyond_the_first_1024_bytes(self) -> None:
    assert refused(validate_document_magic_bytes(with_preamble("x" * 1025), "application/pdf"), "kunde inte verifieras")

  def test_still_rejects_html_and_plain_text_declared_as_pdf(self) -> None:
    assert refused(validate_document_magic_bytes(buf("<html><body>Your invoice</body></html>"), "application/pdf"), "kunde inte verifieras")
    assert refused(validate_document_magic_bytes(buf("JVBERi0xLjQKJcOkw7zDtsO"), "application/pdf"), "kunde inte verifieras")

  def test_images_stay_strict_at_offset_0(self) -> None:
    png = bytes([0x0A, 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
    assert refused(validate_document_magic_bytes(png, "image/png"), "kunde inte verifieras")


class TestHeicHeif:
  def test_detects_hevc_coded_brands_as_heic_and_miaf_brands_as_heif(self) -> None:
    for brand in ("heic", "heix", "heim", "heis", "hevc", "hevx", "hevm", "hevs"):
      assert detect_file_magic(iso_bmff(brand)) == "image/heic", brand
    for brand in ("mif1", "msf1"):
      assert detect_file_magic(iso_bmff(brand)) == "image/heif", brand
    # Other ISO-BMFF brands (video containers) stay undetected.
    assert detect_file_magic(iso_bmff("isom")) is None
    assert detect_file_magic(iso_bmff("qt  ")) is None

  def test_accepts_a_heic_brand_file_under_both_declared_family_members(self) -> None:
    assert validate_document_magic_bytes(iso_bmff("heic"), "image/heic") is None
    assert validate_document_magic_bytes(iso_bmff("heic"), "image/heif") is None

  def test_accepts_a_mif1_brand_file_under_both_declared_family_members(self) -> None:
    assert validate_document_magic_bytes(iso_bmff("mif1"), "image/heif") is None
    assert validate_document_magic_bytes(iso_bmff("mif1"), "image/heic") is None

  def test_rejects_garbage_bytes_declared_heic(self) -> None:
    garbage = b"this is not an image at all"
    assert refused(validate_document_magic_bytes(garbage, "image/heic"), "kunde inte verifieras")
    assert refused(validate_document_magic_bytes(garbage, "image/heif"), "kunde inte verifieras")

  def test_rejects_jpeg_bytes_declared_heic_as_a_type_mismatch(self) -> None:
    jpeg = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46])
    assert refused(validate_document_magic_bytes(jpeg, "image/heic"), "matchar inte")

  def test_does_not_loosen_validation_for_other_declared_types(self) -> None:
    assert refused(validate_document_magic_bytes(iso_bmff("heic"), "image/jpeg"), "matchar inte")


COMPANY = "11111111-1111-4111-8111-111111111111"
USER = "22222222-2222-4222-8222-222222222222"


class TestStorageKeyLayoutHelpers:
  def test_builds_a_company_scoped_key_and_sanitizes_the_filename(self) -> None:
    assert build_document_storage_path(COMPANY, USER, "Kvitto å ä ö.pdf", 1700000000000) == f"documents/{COMPANY}/{USER}/1700000000000_Kvitto.pdf"
    assert build_document_storage_path(COMPANY, USER, "faktura 2026-05.pdf", 1700000000000) == f"documents/{COMPANY}/{USER}/1700000000000_faktura_2026-05.pdf"

  def test_builds_deterministic_pending_and_permanent_keys_for_a_reserved_upload(self) -> None:
    upload_id = "33333333-3333-4333-8333-333333333333"
    assert build_pending_document_storage_path(COMPANY, USER, upload_id, "faktura 1.pdf") == f"documents/{COMPANY}/{USER}/pending/{upload_id}_faktura_1.pdf"
    assert build_reserved_document_storage_path(COMPANY, USER, upload_id, "faktura 1.pdf") == f"documents/{COMPANY}/{USER}/{upload_id}_faktura_1.pdf"

  def test_recognises_company_scoped_keys(self) -> None:
    assert is_company_scoped_document_path(f"documents/{COMPANY}/{USER}/1_a.pdf", COMPANY) is True
    assert is_company_scoped_document_path(f"documents/{USER}/1_a.pdf", COMPANY) is False

  def test_translates_legacy_to_company_scoped_and_back(self) -> None:
    legacy = f"documents/{USER}/1_a.pdf"
    scoped = f"documents/{COMPANY}/{USER}/1_a.pdf"
    assert company_scoped_document_path(legacy, COMPANY) == scoped
    assert legacy_document_path(scoped, COMPANY) == legacy
    assert company_scoped_document_path(scoped, COMPANY) is None
    assert legacy_document_path(legacy, COMPANY) is None

  def test_offers_no_alternate_for_keys_outside_the_documents_root(self) -> None:
    foreign = f"{USER}/audit-packages/1_archive.zip"
    assert company_scoped_document_path(foreign, COMPANY) is None
    assert document_storage_path_candidates(foreign, COMPANY) == [foreign]

  def test_lists_the_stored_pointer_first_then_the_alternate_layout(self) -> None:
    legacy = f"documents/{USER}/1_a.pdf"
    scoped = f"documents/{COMPANY}/{USER}/1_a.pdf"
    assert document_storage_path_candidates(legacy, COMPANY) == [legacy, scoped]
    assert document_storage_path_candidates(scoped, COMPANY) == [scoped, legacy]
    assert document_storage_path_candidates(legacy, None) == [legacy]


PNG_BYTES = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])


class TestResolveStoredMimeType:
  def test_returns_the_sniffed_type_for_binary_formats_including_the_heic_heif_family_swap(self) -> None:
    assert resolve_stored_mime_type(pdf_buffer(), "application/pdf") == "application/pdf"
    assert resolve_stored_mime_type(PNG_BYTES, "image/png") == "image/png"
    assert resolve_stored_mime_type(iso_bmff("heic"), "image/heif") == "image/heic"
    assert resolve_stored_mime_type(iso_bmff("mif1"), "image/heic") == "image/heif"

  def test_keeps_the_declared_type_for_the_shape_checked_text_formats(self) -> None:
    assert resolve_stored_mime_type(buf('<?xml version="1.0"?><Invoice/>'), "application/xml") == "application/xml"
    assert resolve_stored_mime_type(buf('<?xml version="1.0"?><Invoice/>'), "text/xml") == "text/xml"
    assert resolve_stored_mime_type(buf("<!doctype html><html></html>"), "text/html") == "text/html"
    assert resolve_stored_mime_type(buf('<?xml version="1.0"?><html/>'), "application/xhtml+xml") == "application/xhtml+xml"
    assert resolve_stored_mime_type(buf('{"a":1}'), "application/json") == "application/json"

  def test_sniffs_an_undeclared_type_and_stores_none_rather_than_an_unverified_string(self) -> None:
    assert resolve_stored_mime_type(pdf_buffer(), None) == "application/pdf"
    assert resolve_stored_mime_type(pdf_buffer(), "") == "application/pdf"
    assert resolve_stored_mime_type(buf("just text"), None) is None
