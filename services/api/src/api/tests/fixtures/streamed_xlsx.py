"""Excel workbooks written part by part and zipped the way a streaming writer zips: the port of Accounted's
tests/fixtures/streamed-xlsx.ts.

The zip has general purpose flag bit 3, zeros in the local header and the CRC and sizes in a data descriptor after the
data, as an export service writes it. With the entries stored (no compression, the default here) SheetJS 0.20.3 could
not open such a zip ("Bad compressed size"), which is how Handelsbanken's Excel export of account transactions failed
in November 2026; deflated entries it could.

The parts are hand-written rather than produced by a workbook library, so the reader is tested against a writer other
than itself: shared strings, numbers with and without a number format, dates as Excel day numbers with a date format,
merged cells and styled empty rows. Synthetic rows only. A stored workbook is Accounted's byte for byte (pinned by
services/api/src/api/tests/parity/platform/test_parity_test_fixtures.py); a deflated one inflates to the same parts.
"""

import struct
import zlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal, TypedDict

from api.common.js_json import js_number
from api.common.xml import escape_xml


class Amount(TypedDict):
  amount: int | float | Decimal


class _DateCellRequired(TypedDict):
  date: str


class DateCell(_DateCellRequired, total=False):
  format: Literal["short"]


# One cell. A date is the day number Excel stores, shown as yyyy-mm-dd or, with format 'short', in Excel's default
# short date format.
type XlsxCell = str | int | float | Decimal | Amount | DateCell | None


@dataclass
class XlsxSheet:
  rows: list[list[XlsxCell]]
  # Merged ranges as Excel writes them ("A1:E1").
  merges: list[str] = field(default_factory=list)
  # Styled empty rows after the table: a writer that pads the sheet leaves them.
  trailing_empty_rows: int = 0


# Cell styles (cellXfs): 0 General, 1 yyyy-mm-dd, 2 #,##0.00, 3 Excel's short date (m/d/yy).
STYLE_ISO_DATE = 1
STYLE_AMOUNT = 2
STYLE_SHORT_DATE = 3


def _number(value: int | float | Decimal) -> str:
  """A number as JS template literals print it."""
  if isinstance(value, Decimal):
    return js_number(int(value)) if value == value.to_integral_value() else format(value.normalize(), "f")
  return js_number(value)


def excel_day_number(iso: str) -> int:
  """Excel's day number for a calendar date (the 1900 system)."""
  return (date.fromisoformat(iso) - date(1899, 12, 30)).days


def column_name(index: int) -> str:
  """XLSX.utils.encode_col: 0 is A, 25 is Z, 26 is AA."""
  name = ""
  n = index + 1
  while n > 0:
    n, rem = divmod(n - 1, 26)
    name = chr(65 + rem) + name
  return name


def _cell_xml(cell: XlsxCell, ref: str, string_index: "dict[str, int]") -> str:
  if isinstance(cell, str):
    at = string_index.setdefault(cell, len(string_index))
    return f'<c r="{ref}" t="s"><v>{at}</v></c>'
  if isinstance(cell, int | float | Decimal):
    return f'<c r="{ref}"><v>{_number(cell)}</v></c>'
  if isinstance(cell, dict) and "amount" in cell:
    return f'<c r="{ref}" s="{STYLE_AMOUNT}"><v>{_number(cell["amount"])}</v></c>'  # type: ignore[typeddict-item]
  assert isinstance(cell, dict)
  style = STYLE_SHORT_DATE if cell.get("format") == "short" else STYLE_ISO_DATE
  return f'<c r="{ref}" s="{style}"><v>{excel_day_number(cell["date"])}</v></c>'  # type: ignore[typeddict-item]


def xlsx_parts(sheet: XlsxSheet) -> dict[str, str]:
  """The parts of a one-sheet workbook, by path inside the zip."""
  string_index: dict[str, int] = {}
  last_column = 0
  row_xml: list[str] = []
  for r, row in enumerate(sheet.rows):
    cells: list[str] = []
    for c, cell in enumerate(row):
      if cell is None or cell == "":
        continue
      last_column = max(last_column, c)
      cells.append(_cell_xml(cell, f"{column_name(c)}{r + 1}", string_index))
    row_xml.append(f'<row r="{r + 1}">{"".join(cells)}</row>')
  for i in range(1, sheet.trailing_empty_rows + 1):
    r = len(sheet.rows) + i
    row_xml.append(f'<row r="{r}"><c r="A{r}" s="{STYLE_AMOUNT}"/><c r="{column_name(last_column)}{r}" s="{STYLE_AMOUNT}"/></row>')
  last_row = len(sheet.rows) + sheet.trailing_empty_rows
  strings = list(string_index)

  ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
  rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
  pkg_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
  head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
  ct = "application/vnd.openxmlformats-officedocument.spreadsheetml"
  merges = f'<mergeCells count="{len(sheet.merges)}">{"".join(f'<mergeCell ref="{ref}"/>' for ref in sheet.merges)}</mergeCells>' if sheet.merges else ""

  return {
    "[Content_Types].xml": "".join(
      [
        f'{head}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        f'<Override PartName="/xl/workbook.xml" ContentType="{ct}.sheet.main+xml"/>',
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{ct}.worksheet+xml"/>',
        f'<Override PartName="/xl/styles.xml" ContentType="{ct}.styles+xml"/>',
        f'<Override PartName="/xl/sharedStrings.xml" ContentType="{ct}.sharedStrings+xml"/>',
        "</Types>",
      ]
    ),
    "_rels/.rels": (
      f'{head}<Relationships xmlns="{pkg_rel_ns}"><Relationship Id="rId1" Type="{rel_ns}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    ),
    "xl/workbook.xml": (f'{head}<workbook xmlns="{ns}" xmlns:r="{rel_ns}"><sheets><sheet name="Transaktioner" sheetId="1" r:id="rId1"/></sheets></workbook>'),
    "xl/_rels/workbook.xml.rels": "".join(
      [
        f'{head}<Relationships xmlns="{pkg_rel_ns}">',
        f'<Relationship Id="rId1" Type="{rel_ns}/worksheet" Target="worksheets/sheet1.xml"/>',
        f'<Relationship Id="rId2" Type="{rel_ns}/styles" Target="styles.xml"/>',
        f'<Relationship Id="rId3" Type="{rel_ns}/sharedStrings" Target="sharedStrings.xml"/>',
        "</Relationships>",
      ]
    ),
    "xl/styles.xml": "".join(
      [
        f'{head}<styleSheet xmlns="{ns}">',
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/></numFmts>',
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>',
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>',
        '<borders count="1"><border/></borders>',
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>',
        '<cellXfs count="4">',
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>',
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>',
        '<xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>',
        '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>',
        "</cellXfs></styleSheet>",
      ]
    ),
    "xl/sharedStrings.xml": (
      f'{head}<sst xmlns="{ns}" count="{len(strings)}" uniqueCount="{len(strings)}">'
      + "".join(f'<si><t xml:space="preserve">{escape_xml(text)}</t></si>' for text in strings)
      + "</sst>"
    ),
    "xl/worksheets/sheet1.xml": "".join(
      [
        f'{head}<worksheet xmlns="{ns}" xmlns:r="{rel_ns}">',
        f'<dimension ref="A1:{column_name(last_column)}{last_row}"/>',
        f"<sheetData>{''.join(row_xml)}</sheetData>" + merges + "</worksheet>",
      ]
    ),
  }


def streamed_zip(files: dict[str, str], *, descriptor_signature: bool = True, deflate: bool = False) -> bytes:
  """The files as a streamed zip: flag bit 3, sizes and CRC in a data descriptor after each entry's data (with its
  optional signature, or without), and the real values only in the central directory. Entries are stored, the shape
  the reader failed on, unless `deflate` asks for the common compressed one."""
  method = 8 if deflate else 0
  body: list[bytes] = []
  directory: list[bytes] = []
  offset = 0
  for name, text in files.items():
    name_bytes = name.encode()
    data = text.encode()
    if deflate:
      compressor = zlib.compressobj(wbits=-15)
      written = compressor.compress(data) + compressor.flush()
    else:
      written = data
    crc = zlib.crc32(data)

    # Version needed 20, flag bit 3 (CRC and sizes follow the data); CRC and sizes stay 0.
    local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0008, method, 0, 0, 0, 0, 0, len(name_bytes), 0)
    descriptor = struct.pack("<III", crc, len(written), len(data))
    if descriptor_signature:
      descriptor = struct.pack("<I", 0x08074B50) + descriptor
    central = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x0008, method, 0, 0, crc, len(written), len(data), len(name_bytes), 0, 0, 0, 0, 0, offset)

    body += [local, name_bytes, written, descriptor]
    directory += [central, name_bytes]
    offset += 30 + len(name_bytes) + len(written) + len(descriptor)

  directory_size = sum(len(part) for part in directory)
  end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(files), len(files), directory_size, offset, 0)
  return b"".join([*body, *directory, end])


def streamed_xlsx(sheet: XlsxSheet, *, descriptor_signature: bool = True, deflate: bool = False) -> bytes:
  """A one-sheet workbook as a streamed zip."""
  return streamed_zip(xlsx_parts(sheet), descriptor_signature=descriptor_signature, deflate=deflate)


# Handelsbanken's Excel export of account transactions: a title and the account above the column header
# (Reskontradatum, Transaktionsdatum, Text, Belopp, Saldo), booking dates as date cells, amounts and balances as
# numbers. The header and columns follow the bank's CSV download and the open-source handelsbanken-xlsx reader in
# gigurra/subscription-detector (2026); the real customer files were not available.
HANDELSBANKEN_XLSX_ROWS: list[list[XlsxCell]] = [
  ["Kontotransaktioner"],
  ["Kontonummer", "6789 123 456 789"],
  ["Period", "2026-11-01 - 2026-11-16"],
  [],
  ["Reskontradatum", "Transaktionsdatum", "Text", "Belopp", "Saldo"],
  [{"date": "2026-11-16"}, {"date": "2026-11-14"}, "KORTKÖP CLAS OHLSON", {"amount": Decimal("-199.5")}, {"amount": Decimal("10234.75")}],
  [{"date": "2026-11-13"}, {"date": "2026-11-13"}, "Prel KORTKÖP ICA NÄRA", {"amount": Decimal("-89")}, {"amount": Decimal("10434.25")}],
  [{"date": "2026-11-12"}, {"date": "2026-11-12"}, "INSÄTTNING KUND AB", {"amount": Decimal("12500")}, {"amount": Decimal("10434.25")}],
  [{"date": "2026-11-03"}, {"date": "2026-11-02"}, "BG LEVERANTÖR AB", {"amount": Decimal("-2065.75")}, {"amount": Decimal("-2065.75")}],
]
