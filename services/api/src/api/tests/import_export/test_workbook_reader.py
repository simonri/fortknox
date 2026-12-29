"""The spreadsheet reader against what SheetJS 0.20.3 read from the same files (tests/fixtures/workbooks: the files and
its answers, both written by it), the text a workbook becomes on its way to the bank parsers, and the cases of
src/lib/import/shared/__tests__/workbook-reader.test.ts."""

import json
import re
import struct
import time
import zipfile
from collections.abc import Callable
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from api.common.error_messages import get_error_message
from api.common.errors import classify_error
from api.sie.bank_file.workbook import decode_bank_file, is_workbook_file, workbook_to_text
from api.sie.shared import ssf
from api.sie.shared.workbook_reader import UnreadableWorkbookError, read_best_sheet, read_best_sheet_values
from api.tests.fixtures.damaged_xlsx import damaged_xlsx
from api.tests.fixtures.streamed_xlsx import XlsxSheet, streamed_xlsx
from api.tests.import_export.workbooks import xlsx
from xlrd.compdoc import CompDocError

_FILES = Path(__file__).parent.parent / "fixtures" / "workbooks"
_EXPECTED: dict[str, dict[str, Any]] = json.loads((_FILES / "expected.json").read_text())
_NUMBER_FORMATS: list[tuple[str, bool, list[tuple[Any, str | None]]]] = json.loads((_FILES / "number_formats.json").read_text())
_BANK_TEXT = "\n".join(
  [
    "Bokföringsdag;Text;Belopp;Saldo;Flagga;Tid",
    '2025-10-03;"Kortköp; ""ICA""";-1234,5;10075,25;TRUE;1900-01-00',
    "rad bryt;;0;1000000;FALSE",
    "2023-03-15;mellan;12;0,3333333333333333",
  ]
)


_ROWS = [["Kundnummer", "Namn"], ["1001", "Kund AB"]]
_MANY_ROWS = [["Kundnummer", "Namn", "Ort"], *([str(1000 + i), f"Kund {i} AB", "Göteborg" if i % 2 else "Stockholm"] for i in range(400))]


def _repacked(data: bytes, *, drop: str | None = None, replace: dict[str, tuple[bytes, bytes]] | None = None) -> bytes:
  """The workbook zipped anew without the part `drop` and with (old, new) replaced once in the named parts."""
  out = BytesIO()
  with zipfile.ZipFile(BytesIO(data)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
    assert drop is None or drop in source.namelist()
    for name in source.namelist():
      if name != drop:
        content = source.read(name)
        for old, new in [(replace or {})[name]] if name in (replace or {}) else []:
          assert old in content
          content = content.replace(old, new, 1)
        target.writestr(name, content)
  return out.getvalue()


def _directory_entry(data: bytes | bytearray, part: str) -> int:
  """Where the part's central directory entry starts."""
  return data.rindex(part.encode()) - 46


@pytest.mark.parametrize("name", _EXPECTED)
def test_reads_the_text_the_spreadsheet_shows(name: str) -> None:
  best = read_best_sheet((_FILES / name).read_bytes(), name)
  assert (best.sheet_name, best.rows) == (_EXPECTED[name]["sheet"], _EXPECTED[name]["text"])


@pytest.mark.parametrize("name", [name for name, expected in _EXPECTED.items() if "values" in expected])
def test_reads_each_cells_value(name: str) -> None:
  assert read_best_sheet_values((_FILES / name).read_bytes(), name).rows == _EXPECTED[name]["values"]


@pytest.mark.parametrize(("fmt", "is_date", "cases"), _NUMBER_FORMATS, ids=[fmt for fmt, _, _ in _NUMBER_FORMATS])
def test_number_formats(fmt: str, is_date: bool, cases: list[tuple[Any, str | None]]) -> None:
  assert ssf.is_date_format(fmt) == is_date
  for value, expected in cases:
    if expected is None:
      with pytest.raises(ssf.FormatError):
        ssf.format_number(fmt, value)
    else:
      assert (ssf.format_text(fmt, value) if isinstance(value, str) else ssf.format_number(fmt, float(value))) == expected, value


class TestReads:
  @pytest.mark.parametrize(
    "data",
    [
      "Namn,Ort\nAcme,GÖTEBORG\nBeta,KÄRRA\n".encode(),
      b"\xef\xbb\xbf" + "Namn,Ort\nAcme,GÖTEBORG\nBeta,KÄRRA\n".encode(),
      "Namn,Ort\nAcme,GÖTEBORG\nBeta,KÄRRA\n".encode("cp1252"),
    ],
    ids=["utf-8", "utf-8 with a mark", "windows-1252"],
  )
  def test_a_csv_file_in_its_own_encoding(self, data: bytes) -> None:
    assert read_best_sheet(data, "lev.csv").rows == [["Namn", "Ort"], ["Acme", "GÖTEBORG"], ["Beta", "KÄRRA"]]

  @pytest.mark.parametrize("filename", ["data.xlsx", "data.xls"])
  def test_a_workbook_by_its_bytes_whatever_its_name(self, filename: str) -> None:
    assert read_best_sheet(xlsx([["Namn", "Ort"], ["Acme", "GÖTEBORG"]]), filename).rows == [["Namn", "Ort"], ["Acme", "GÖTEBORG"]]

  @pytest.mark.parametrize("deflate", [False, True])
  def test_a_workbook_from_a_streaming_zip_writer(self, deflate: bool) -> None:
    assert read_best_sheet(streamed_xlsx(XlsxSheet([*_ROWS]), deflate=deflate), "kunder.xlsx").rows == _ROWS

  def test_a_deflated_workbook_and_the_same_one_from_another_writer(self) -> None:
    data = xlsx(_MANY_ROWS)
    assert read_best_sheet(data, "kunder.xlsx").rows == _MANY_ROWS
    assert read_best_sheet(_repacked(data), "kunder.xlsx").rows == _MANY_ROWS

  def test_bytes_that_are_no_zip(self) -> None:
    assert read_best_sheet(b"Namn;Ort\n", "kunder.xlsx").rows == [["Namn", "Ort"]]


class TestBankText:
  @pytest.mark.parametrize("name", ["statement.xlsx", "biff8.xls"])
  def test_writes_cells_as_a_swedish_bank_csv_does(self, name: str) -> None:
    assert workbook_to_text((_FILES / name).read_bytes(), name) == _BANK_TEXT

  def test_takes_the_sheet_with_the_most_rows_in_use(self) -> None:
    assert workbook_to_text(xlsx([["a"], ["b"]], before=[["omslag"]]), "x.xlsx") == "a\nb"

  def test_tells_a_workbook_by_its_bytes(self) -> None:
    workbook = xlsx([[date(2025, 10, 3)]])
    assert is_workbook_file(workbook, "kontoutdrag.csv")
    assert is_workbook_file(b"\xef\xbb\xbf \n<table>", "kontoutdrag.xls")
    assert not is_workbook_file(b"<Document/>", "camt053.xml")
    assert decode_bank_file(b"Datum;Belopp", "kontoutdrag.xls") == ("Datum;Belopp", False)


class TestUnreadable:
  def test_a_damaged_part_is_refused(self) -> None:
    data = bytearray(xlsx([["Benämning"] * 40] * 40))
    info = zipfile.ZipFile(BytesIO(bytes(data))).getinfo("xl/worksheets/sheet1.xml")
    at = info.header_offset + 30 + len(info.filename) + info.compress_size // 2
    data[at] ^= 0xFF
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet(bytes(data), "x.xlsx")

  def test_refuses_a_file_with_damage_in_a_part_it_does_not_read(self) -> None:
    buffer = BytesIO(xlsx([["A"], ["1"]]))
    with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as archive:
      archive.writestr("docProps/thumbnail.txt", "bild " * 500)
    data = bytearray(buffer.getvalue())
    info = zipfile.ZipFile(BytesIO(bytes(data))).getinfo("docProps/thumbnail.txt")
    data[info.header_offset + 30 + len(info.filename) + info.compress_size // 2] ^= 0xFF
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet(bytes(data), "x.xlsx")

  def test_refuses_a_part_that_does_not_inflate_to_its_declared_size(self) -> None:
    data = bytearray(xlsx([["A"], ["1"]]))
    entry = data.rindex(b"PK\x01\x02")
    data[entry + 24 : entry + 28] = (int.from_bytes(data[entry + 24 : entry + 28], "little") + 1).to_bytes(4, "little")
    with pytest.raises(UnreadableWorkbookError, match="declared size"):
      read_best_sheet(bytes(data), "x.xlsx")

  @pytest.mark.parametrize("part", ["xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"])
  def test_refuses_a_workbook_whose_sheet_part_is_missing_whichever_sheet_it_is(self, part: str) -> None:
    data = _repacked(xlsx(_ROWS, before=[["Info"]]), drop=part)
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet(data, "kunder.xlsx")
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet_values(data, "budget.xlsx")

  @pytest.mark.parametrize(
    "data",
    [
      pytest.param(b"\x89PNG\r\n\x1a\n" + bytes(16), id="png"),
      pytest.param(b"II*\x00\x08\x00\x00\x00", id="tiff"),
      pytest.param(b"{\\rtf1\\ansi Hej}", id="rtf"),
      pytest.param(b'TABLE\r\n0,1\r\n"EXCEL"\r\n', id="dif"),
      pytest.param(b"\x03\x7e\x01\x01" + bytes(28), id="dbase"),
      pytest.param(b"\x00\x00\x02\x00\x06\x04\x06\x00" + bytes(8), id="lotus"),
      pytest.param(b"\x09\x02\x06\x00\x00\x00\x10\x00\x00\x00", id="biff3"),
      pytest.param(b"\x09\x04\x06\x00\x00\x00\x10\x00\x00\x00", id="biff4"),
    ],
  )
  def test_refuses_a_format_it_does_not_read_instead_of_showing_it_as_text(self, data: bytes) -> None:
    with pytest.raises(UnreadableWorkbookError, match=r"^The workbook could not be read: \S"):
      read_best_sheet(data, "kontoutdrag.xls")

  def test_refuses_a_file_that_was_cut_off_naming_the_reason(self) -> None:
    with pytest.raises(UnreadableWorkbookError, match=r"^The workbook could not be read: \S") as refused:
      read_best_sheet(streamed_xlsx(XlsxSheet([*_ROWS]))[:600], "kunder.xlsx")
    assert isinstance(refused.value.__cause__, Exception)

  @pytest.mark.parametrize("name", ["biff8.xls", "biff5.xls"])
  @pytest.mark.parametrize("read", [read_best_sheet, read_best_sheet_values])
  def test_refuses_an_xls_that_was_cut_off(self, name: str, read: Callable[[bytes, str], object]) -> None:
    data = (_FILES / name).read_bytes()
    with pytest.raises(UnreadableWorkbookError) as refused:
      read(data[: len(data) // 10], name)
    assert classify_error(refused.value).code == "IMPORT_WORKBOOK_UNREADABLE"

  @pytest.mark.parametrize("name", ["biff8.xls", "biff5.xls"])
  def test_refuses_an_xls_with_a_corrupt_ole2_header(self, name: str) -> None:
    data = bytearray((_FILES / name).read_bytes())
    data[28:30] = b"\x00\x00"  # The byte order mark.
    with pytest.raises(UnreadableWorkbookError) as refused:
      read_best_sheet(bytes(data), name)
    assert isinstance(refused.value.__cause__, CompDocError)

  @pytest.mark.parametrize("name", ["biff8.xls", "biff5.xls"])
  def test_refuses_an_xls_that_names_no_sheet(self, name: str) -> None:
    data = (_FILES / name).read_bytes()
    boundsheet = re.compile(rb"\x85\x00(?=[\x07-\x28]\x00)")
    assert len(boundsheet.findall(data)) == 2
    with pytest.raises(UnreadableWorkbookError, match="no worksheet"):
      read_best_sheet(boundsheet.sub(b"\xff\x0f", data), name)

  @pytest.mark.parametrize("fill", [0x00, 0xFF])
  def test_refuses_a_damaged_sheet_at_once(self, fill: int) -> None:
    data = damaged_xlsx(_MANY_ROWS, fill)
    started = time.perf_counter()
    with pytest.raises(UnreadableWorkbookError) as refused:
      read_best_sheet(data, "kunder.xlsx")
    assert time.perf_counter() - started < 2
    assert classify_error(refused.value).code == "IMPORT_WORKBOOK_UNREADABLE"
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet_values(data, "budget.xlsx")

  def test_refuses_an_entry_that_declares_a_small_size_and_inflates_large(self) -> None:
    part = "xl/worksheets/sheet1.xml"
    source = xlsx(_MANY_ROWS)
    size = zipfile.ZipFile(BytesIO(source)).getinfo(part).file_size
    data = bytearray(_repacked(source, replace={part: (b"<sheetData>", b"<sheetData>" + b" " * (16 * 1024 * 1024))}))
    assert len(data) < 256 * 1024
    entry = _directory_entry(data, part)
    data[entry + 24 : entry + 28] = struct.pack("<I", size)
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet(bytes(data), "kunder.xlsx")

  def test_refuses_an_entry_whose_content_does_not_match_its_checksum(self) -> None:
    data = bytearray(xlsx(_MANY_ROWS))
    data[_directory_entry(data, "xl/worksheets/sheet1.xml") + 16] ^= 1
    with pytest.raises(UnreadableWorkbookError):
      read_best_sheet(bytes(data), "kunder.xlsx")

  def test_is_a_refusal_with_the_way_forward_wherever_it_is_caught(self) -> None:
    error = UnreadableWorkbookError(ValueError("File is password-protected"))
    classified = classify_error(error)
    assert (classified.code, classified.transient) == ("IMPORT_WORKBOOK_UNREADABLE", False)
    message = str(get_error_message(error))
    assert message.startswith("Filen kunde inte läsas. Den kan vara skadad eller lösenordsskyddad. ")
    assert message.endswith("spara den utan lösenord som Excel-arbetsbok (.xlsx) eller som CSV och ladda upp den igen.")
    assert "save it without a password as an Excel workbook (.xlsx) or as CSV" in str(get_error_message(error, locale="en"))

  def test_a_letter_outside_ascii_in_the_reason_does_not_make_it_the_users_message(self) -> None:
    error = UnreadableWorkbookError(ValueError("Cannot find file xl/worksheets/Försäljning.xml in zip"))
    assert str(error) == "The workbook could not be read: Cannot find file xl/worksheets/F?rs?ljning.xml in zip"
    assert "Filen kunde inte läsas." in str(get_error_message(error))

  def test_the_reason_has_its_numbers_and_letters_outside_ascii_masked(self) -> None:
    error = UnreadableWorkbookError(ValueError("Bad size: 693 != 1702240364 i Omsättning"))
    assert str(error) == "The workbook could not be read: Bad size: # != # i Oms?ttning"
    assert error.code == "IMPORT_WORKBOOK_UNREADABLE"
