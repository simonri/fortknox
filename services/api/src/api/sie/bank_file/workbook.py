"""Excel workbooks as bank files (port of src/lib/import/bank-file/workbook.ts).

Some banks hand out account history only as a spreadsheet: Länsförsäkringar's kontoutdrag is one .xls file per month
(crm#1236). Every bank parser reads text, so a workbook becomes semicolon-separated text once, here, and then travels
the CSV path: format detection, the parsers, the file hash and the manual column mapping all see the same text. Cells
are written as a Swedish bank CSV writes them: dates as YYYY-MM-DD from the cell's date value (never the display text,
which is in US order), numbers with a decimal comma and no grouping, text as is.
"""

import math
import re

from api.common.js_json import js_number
from api.common.zod import js_trim
from api.sie.shared import ssf
from api.sie.shared.encoding import decode_file_content
from api.sie.shared.workbook_reader import Cell, Sheet, looks_like_markup, read_workbook

WORKBOOK_EXTENSIONS = (".xls", ".xlsx")
_BINARY_MAGIC = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"PK\x03\x04")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def is_workbook_file(data: bytes, filename: str) -> bool:
  """isWorkbookFile: binary Excel content whatever its name, or an HTML table named .xls/.xlsx. A plain text file named
  .xls stays text: the text decode reads its encoding right."""
  return data.startswith(_BINARY_MAGIC) or (filename.lower().endswith(WORKBOOK_EXTENSIONS) and looks_like_markup(data))


def _cell_text(cell: Cell | None) -> str:
  if cell is None or cell.kind == "e":
    return ""
  if cell.kind == "b":
    return "TRUE" if cell.value else "FALSE"
  if not isinstance(cell.value, int | float):
    return cell.value
  if ssf.is_date_format(cell.fmt):
    day = ssf.parse_date_code(cell.value)
    if day is not None and day.y > 0:
      return f"{day.y}-{day.m:02d}-{day.d:02d}"
  return js_number(cell.value).replace(".", ",") if math.isfinite(cell.value) else ""


def _csv_cell(text: str) -> str:
  """One line per row, so a line break inside a cell becomes a space."""
  flat = js_trim(_LINE_BREAK.sub(" ", text))
  return '"' + flat.replace('"', '""') + '"' if ";" in flat or '"' in flat else flat


def _sheet_rows(sheet: Sheet) -> list[list[str]]:
  rows: list[list[str]] = []
  for source in sheet.rows():
    row = [_cell_text(cell) for cell in source]
    while row and not js_trim(row[-1]):
      row.pop()
    if row:
      rows.append(row)
  return rows


def workbook_to_text(data: bytes, filename: str) -> str:
  """workbookToText: the sheet with the most non-empty rows, as semicolon-separated text."""
  # An HTML table's text stays text: reading "2025-10-03" as a date would shift it by the server's time zone.
  workbook = read_workbook(data, filename, raw=True)
  best = max((_sheet_rows(sheet) for sheet in workbook.sheets.values()), key=len, default=[])
  return "\n".join(";".join(_csv_cell(cell) for cell in row) for row in best)


def decode_bank_file(data: bytes, filename: str) -> tuple[str, bool]:
  """decodeBankFile: (the text every bank parser reads, whether the file was a workbook)."""
  if is_workbook_file(data, filename):
    return workbook_to_text(data, filename), True
  return decode_file_content(data), False
