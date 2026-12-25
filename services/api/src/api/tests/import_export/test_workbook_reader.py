"""The spreadsheet reader against what SheetJS 0.20.3 read from the same files (tests/fixtures/workbooks: the files and
its answers, both written by it), and the text a workbook becomes on its way to the bank parsers."""

import json
import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from api.sie.bank_file.workbook import decode_bank_file, is_workbook_file, workbook_to_text
from api.sie.shared import ssf
from api.sie.shared.encoding import decode_file_content, prepare_content
from api.sie.shared.workbook_reader import UnreadableWorkbookError, read_best_sheet, read_best_sheet_values
from api.tests.import_export.workbooks import xlsx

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

  def test_the_reason_has_its_numbers_and_letters_outside_ascii_masked(self) -> None:
    error = UnreadableWorkbookError(ValueError("Bad size: 693 != 1702240364 i Omsättning"))
    assert str(error) == "The workbook could not be read: Bad size: # != # i Oms?ttning"
    assert error.code == "IMPORT_WORKBOOK_UNREADABLE"


class TestEncoding:
  @pytest.mark.parametrize(
    "data",
    [
      "Malmö åäö".encode(),
      "Malmö åäö".encode("cp1252"),
      b"\xef\xbb\xbf" + "Malmö åäö".encode(),
      b"\xff\xfe" + "Malmö åäö".encode("utf-16-le"),
      b"\xfe\xff" + "Malmö åäö".encode("utf-16-be"),
    ],
    ids=["utf-8", "windows-1252", "utf-8 with a mark", "utf-16 le", "utf-16 be"],
  )
  def test_reads_the_encodings_banks_export(self, data: bytes) -> None:
    assert decode_file_content(data) == "Malmö åäö"

  def test_prepares_text_for_the_parsers(self) -> None:
    assert prepare_content('"sep=;"\r\nDatum;MalmÃ¶\r\n') == "Datum;Malmö\n"
    assert prepare_content("\ufeffDatum") == "Datum"
    assert prepare_content("Datum;Text\rA;B") == "Datum;Text\nA;B"
