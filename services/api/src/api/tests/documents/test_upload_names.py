"""Ports of src/lib/documents/__tests__/upload-file-name.test.ts (4), upload-types.test.ts (8) and
filename-voucher-ref.test.ts (15)."""

import pytest
from api.documents.filename_voucher_ref import parse_voucher_ref_from_file_name
from api.documents.upload_types import (
  ALLOWED_DOCUMENT_TYPES,
  DOCUMENT_UPLOAD_ACCEPT,
  INBOX_UPLOAD_ACCEPT,
  INBOX_UPLOAD_TYPES,
  declared_document_type,
  is_allowed_document_file,
  is_allowed_inbox_file,
  uploaded_file_base_name,
)


class TestUploadedFileBaseName:
  def test_returns_a_bare_filename_unchanged(self) -> None:
    assert uploaded_file_base_name("A31_8c2db060.pdf") == "A31_8c2db060.pdf"

  def test_strips_the_folder_relative_path_chrome_writes_for_a_folder_selection(self) -> None:
    assert (
      uploaded_file_base_name("2026/06/Leverantörsfakturor/A166_90493_62864442_Hetzner_2026-05-13_089000921156.pdf")
      == "A166_90493_62864442_Hetzner_2026-05-13_089000921156.pdf"
    )

  def test_strips_windows_style_separators_too(self) -> None:
    assert uploaded_file_base_name("2026\\01\\Verifikationer\\A17_kvitto.pdf") == "A17_kvitto.pdf"

  def test_keeps_dots_spaces_and_swedish_characters_inside_the_name(self) -> None:
    assert uploaded_file_base_name("2026/01/A17_Förhandsavi 2026 Årsavgift 734 314 922.pdf") == "A17_Förhandsavi 2026 Årsavgift 734 314 922.pdf"
    assert uploaded_file_base_name("A31.kvitto.v2.pdf") == "A31.kvitto.v2.pdf"


class TestDeclaredDocumentType:
  def test_reads_a_csv_as_text_csv_whatever_the_browser_called_it(self) -> None:
    assert declared_document_type({"name": "export.csv", "type": "text/csv"}) == "text/csv"
    assert declared_document_type({"name": "export.csv", "type": "application/vnd.ms-excel"}) == "text/csv"
    assert declared_document_type({"name": "EXPORT.CSV", "type": ""}) == "text/csv"
    assert declared_document_type({"name": "export.csv", "type": "application/octet-stream"}) == "text/csv"
    assert declared_document_type({"name": "export.csv", "type": "text/plain"}) == "text/csv"

  def test_keeps_a_real_excel_file_excel_and_never_rewrites_a_declared_type_for_other_extensions(self) -> None:
    assert declared_document_type({"name": "bok.xls", "type": "application/vnd.ms-excel"}) == "application/vnd.ms-excel"
    assert declared_document_type({"name": "kvitto.pdf", "type": "image/jpeg"}) == "image/jpeg"
    assert declared_document_type({"name": "anteckning.txt", "type": "text/plain"}) == "text/plain"

  def test_takes_office_types_from_the_extension_when_the_browser_declared_none(self) -> None:
    assert declared_document_type({"name": "avtal.docx", "type": ""}) == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert declared_document_type({"name": "protokoll.odt", "type": "application/octet-stream"}) == "application/vnd.oasis.opendocument.text"
    assert declared_document_type({"name": "IMG_7484.heic", "type": ""}) == "image/heic"
    assert declared_document_type({"name": "okänd.xyz", "type": ""}) == ""
    assert declared_document_type({"name": "utan-filändelse", "type": ""}) == ""
    assert declared_document_type({"name": None, "type": ""}) == ""


class TestIsAllowedDocumentFile:
  def test_accepts_csv_office_files_and_receipts_refuses_the_rest(self) -> None:
    assert is_allowed_document_file({"name": "export.csv", "type": "application/vnd.ms-excel"}) is True
    assert is_allowed_document_file({"name": "export.csv", "type": ""}) is True
    assert is_allowed_document_file({"name": "avtal.docx", "type": ""}) is True
    assert is_allowed_document_file({"name": "kvitto.pdf", "type": "application/pdf"}) is True
    assert is_allowed_document_file({"name": "IMG_7484.heic", "type": ""}) is True
    assert is_allowed_document_file({"name": "run.exe", "type": "application/x-msdownload"}) is False
    assert is_allowed_document_file({"name": "arkiv.zip", "type": "application/zip"}) is False


class TestDocumentUploadAccept:
  def test_offers_exactly_the_extensions_whose_type_the_allowlist_accepts(self) -> None:
    extensions = DOCUMENT_UPLOAD_ACCEPT.split(",")
    assert ".csv" in extensions
    assert ".docx" in extensions
    for ext in extensions:
      assert ext.startswith(".")
      assert declared_document_type({"name": f"f{ext}", "type": ""}) in ALLOWED_DOCUMENT_TYPES

  def test_leaves_heic_out_so_ios_transcodes_a_library_pick_to_jpeg_while_the_allowlist_still_takes_a_dropped_one(self) -> None:
    assert ".heic" not in DOCUMENT_UPLOAD_ACCEPT.split(",")
    assert ".heif" not in DOCUMENT_UPLOAD_ACCEPT.split(",")
    assert is_allowed_document_file({"name": "IMG_7484.heic", "type": "image/heic"}) is True


class TestInboxUploadAccept:
  def test_offers_only_what_the_inbox_route_takes_no_office_files(self) -> None:
    extensions = INBOX_UPLOAD_ACCEPT.split(",")
    assert extensions == [".pdf", ".jpg", ".jpeg", ".png", ".webp"]
    for ext in extensions:
      assert declared_document_type({"name": f"f{ext}", "type": ""}) in INBOX_UPLOAD_TYPES

  def test_reads_a_file_the_way_the_inbox_route_does_by_its_declared_type(self) -> None:
    assert is_allowed_inbox_file({"type": "image/heic"}) is True
    assert is_allowed_inbox_file({"type": "application/pdf"}) is True
    assert is_allowed_inbox_file({"type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}) is False
    assert is_allowed_inbox_file({"type": ""}) is False


def parsed(file_name: str) -> dict[str, object] | None:
  ref = parse_voucher_ref_from_file_name(file_name)
  return ref.to_dict() if ref is not None else None


class TestParseVoucherRefFromFileName:
  def test_parses_the_speedledger_prefix_form(self) -> None:
    assert parsed("A31_8c2db060-79ba-4b6e-9f3d-4b0042aa5c52.pdf") == {"series": "A", "number": 31, "pattern": "series_number", "autoSelectable": True}

  def test_parses_a_bare_series_number_filename(self) -> None:
    ref = parse_voucher_ref_from_file_name("V123.pdf")
    assert ref is not None and (ref.series, ref.number) == ("V", 123)

  @pytest.mark.parametrize(
    ("file_name", "series", "number"),
    [
      ("A-31 kvitto.pdf", "A", 31),
      ("A_31.jpg", "A", 31),
      ("A 31 leverantorsfaktura.png", "A", 31),
      ("2024-A-31.pdf", "A", 31),
      ("2024_A31_underlag.pdf", "A", 31),
      ("ver_A31.pdf", "A", 31),
      ("Verifikat A31.pdf", "A", 31),
      ("BC7.pdf", "BC", 7),
    ],
  )
  def test_parses(self, file_name: str, series: str, number: int) -> None:
    ref = parse_voucher_ref_from_file_name(file_name)
    assert ref is not None and (ref.series, ref.number) == (series, number)

  def test_uppercases_the_series_so_a_lowercase_export_still_joins(self) -> None:
    ref = parse_voucher_ref_from_file_name("a31_x.pdf")
    assert ref is not None and ref.series == "A"

  @pytest.mark.parametrize(
    "file_name",
    ["A4.pdf", "A4 scan.pdf", "a4.pdf", "A3 ritning.pdf", "A0004.pdf", "A001.pdf", "K10.pdf", "K10 blankett 2024.pdf", "K4.pdf", "N9.pdf", "Q1 2024.pdf"],
  )
  def test_parses_but_never_pre_selects_a_collision_ref(self, file_name: str) -> None:
    ref = parse_voucher_ref_from_file_name(file_name)
    assert ref is not None
    assert ref.auto_selectable is False

  @pytest.mark.parametrize("file_name", ["IMG_0031.jpg", "DSC00123.JPG", "DOC001.pdf", "SCN0007.pdf", "Del 1 av 3.pdf"])
  def test_parses_but_never_pre_selects_a_three_letter_series(self, file_name: str) -> None:
    ref = parse_voucher_ref_from_file_name(file_name)
    assert ref is not None
    assert ref.auto_selectable is False

  @pytest.mark.parametrize(
    ("file_name", "series", "number"), [("A7.pdf", "A", 7), ("A31.pdf", "A", 31), ("K1.pdf", "K", 1), ("K14.pdf", "K", 14), ("LB2.pdf", "LB", 2)]
  )
  def test_keeps_auto_selectable_just_outside_the_collision_list(self, file_name: str, series: str, number: int) -> None:
    assert parsed(file_name) == {"series": series, "number": number, "pattern": "series_number", "autoSelectable": True}

  @pytest.mark.parametrize("value", ["underlag/2024/A31_kvitto.pdf", "underlag\\A31.pdf", "2024/01/31 kvitto.pdf", "2024/01/31"])
  def test_does_not_strip_a_path_component(self, value: str) -> None:
    assert parse_voucher_ref_from_file_name(value) is None

  @pytest.mark.parametrize(
    ("file_name", "number"),
    [
      ("Verifikation 31.pdf", 31),
      ("verifikation31.pdf", 31),
      ("Verifikat 31.pdf", 31),
      ("ver 31.pdf", 31),
      ("ver31.pdf", 31),
      ("VER-31.pdf", 31),
      ("ver.31.pdf", 31),
    ],
  )
  def test_reads_a_series_less_reference_not_a_bogus_series(self, file_name: str, number: int) -> None:
    assert parsed(file_name) == {"series": None, "number": number, "pattern": "number_only", "autoSelectable": False}

  def test_returns_a_series_less_parse_for_a_number_only_name_never_auto_selectable(self) -> None:
    assert parsed("31.pdf") == {"series": None, "number": 31, "pattern": "number_only", "autoSelectable": False}
    ref = parse_voucher_ref_from_file_name("31_kvitto.pdf")
    assert ref is not None and (ref.series, ref.number) == (None, 31)

  @pytest.mark.parametrize(
    "file_name",
    [
      "20240131.pdf",
      "20240131_kvitto.pdf",
      "2024-01-31 kvitto.pdf",
      "2024_01_31.pdf",
      "2024-1-31 kvitto.pdf",
      "2024_1_31.pdf",
      "2024.1.31.pdf",
      "2024 01 31 kvitto.pdf",
      "24-01-31 kvitto.pdf",
      "2024/01/31.pdf",
      "31.01.2024.pdf",
      "31-01-2024.pdf",
      "31_01_2024.pdf",
      "31.1.2024.pdf",
      "24.12.2024 julbord.pdf",
      "03.04.2025 ICA.pdf",
      "12.24.2024.pdf",
      "01-31-2024.pdf",
      "1-31-2024 receipt.pdf",
      "31/1/2024.pdf",
    ],
  )
  def test_refuses_the_date_named_file(self, file_name: str) -> None:
    assert parse_voucher_ref_from_file_name(file_name) is None

  @pytest.mark.parametrize("file_name", ["2024.pdf", "2024_kvitto.pdf", "1999.pdf"])
  def test_refuses_the_year_shaped_series_less_name(self, file_name: str) -> None:
    assert parse_voucher_ref_from_file_name(file_name) is None

  @pytest.mark.parametrize("file_name", ["kvitto.pdf", "Faktura2024.pdf", "A31kvitto.pdf", "Version2_kvitto.pdf", "", ".pdf"])
  def test_returns_null_instead_of_guessing(self, file_name: str) -> None:
    assert parse_voucher_ref_from_file_name(file_name) is None

  def test_rejects_a_zero_voucher_number(self) -> None:
    assert parse_voucher_ref_from_file_name("A0.pdf") is None
    assert parse_voucher_ref_from_file_name("0.pdf") is None

  def test_handles_a_filename_with_no_extension_at_all(self) -> None:
    ref = parse_voucher_ref_from_file_name("A31_8c2db060-79ba-4b6e-9f3d-4b0042aa5c52")
    assert ref is not None and (ref.series, ref.number) == ("A", 31)
