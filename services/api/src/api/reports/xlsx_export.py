"""Generic xlsx workbook builder for reports (port of src/lib/reports/xlsx-export.ts).

Callers describe sheets ({name, columns, rows, map_row}) with a format hint per column; the header row is frozen and the
columns are sized to their content. openpyxl is imported when a workbook is built, not at the top: the column and filename
helpers here are reached from every route.
"""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from typing import Any, Literal

from api.common.js_json import js_number
from api.common.pdf.number_text import js_date_parse_ms
from api.money import js_math_round

ColumnFormat = Literal["text", "currency", "decimal", "date", "integer", "percent"]

UTF8_BOM = "\ufeff"
"""So Excel opens CSV exports with åäö intact."""

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# `decimal` is an amount without the " kr" suffix, for a column whose currency varies per row.
_NUMBER_FORMATS: dict[str, str] = {
  "currency": '#,##0.00 " kr"',
  "decimal": "#,##0.00",
  "date": "yyyy-mm-dd",
  "integer": "#,##0",
  "percent": "0.00%",
}
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def _to_fixed(value: Any) -> Decimal:
  """toFixed(2): the double's own value, half away from zero."""
  return Decimal(float(value)).quantize(Decimal("0.01"), ROUND_HALF_UP)


def _general(value: Any) -> str:
  return js_number(float(value))


def _display_length(value: Any, column_format: str | None) -> int:
  """The formatted width a value takes, for the column's size."""
  if value is None:
    return 0
  if isinstance(value, date):
    return 10
  if not _is_number(value):
    return len("true" if value is True else "false" if value is False else str(value))
  if column_format == "currency":
    return len(f"{_to_fixed(value):,f}") + 3
  if column_format == "decimal":
    return len(f"{_to_fixed(value):,f}")
  if column_format == "integer":
    # As the TS: a negative number's sign counts twice.
    return len(f"{int(js_math_round(float(value))):,}") + (value < 0)
  if column_format == "percent":
    return len(f"{_to_fixed(float(value) * 100):f}") + 1
  return len(_general(value))


def _csv_number(value: Any, column_format: str | None) -> str:
  """A number as SheetJS formats it, on doubles: the fraction is rounded apart from the whole (1.005 is 1.00)."""
  number = float(value)
  if column_format == "percent":
    return f"{js_math_round(number * 100 * 100) / 100:.2f}%"
  if column_format not in ("currency", "decimal", "integer"):
    return _general(value)
  sign, size = "-" if number < 0 else "", abs(number)
  if column_format == "integer":
    return f"{sign}{int(js_math_round(size)):,}"
  whole = math.floor(size)
  carry, fraction = divmod(int(js_math_round((size - whole) * 100)), 100)
  return f"{sign}{whole + carry:,}.{fraction:02d}" + ("  kr" if column_format == "currency" else "")


def _csv_text(value: Any, column_format: str | None) -> str:
  """A cell as SheetJS writes it to CSV: formatted, a date in its default m/d/yy."""
  if value is None:
    return ""
  if isinstance(value, bool):
    return "TRUE" if value else "FALSE"
  if isinstance(value, date):
    return f"{value.month}/{value.day}/{value.year % 100:02d}"
  return _csv_number(value, column_format) if _is_number(value) else str(value)


def _csv(header: Sequence[str], columns: Sequence[Mapping[str, Any]], body: Sequence[Sequence[Any]]) -> bytes:
  def field(text: str) -> str:
    return '"' + text.replace('"', '""') + '"' if re.search(r'[",\n]', text) else text

  first, *others = map(field, header)
  # A file that starts with a bare ID reads as SYLK in Excel, so SheetJS quotes it.
  lines = [",".join(['"ID"' if first == "ID" else first, *others])]
  lines += [",".join(field(_csv_text(v, c.get("format"))) for v, c in zip(row, columns, strict=True)) for row in body]
  return (UTF8_BOM + "\n".join(lines)).encode()


async def report_to_workbook(sheets: Sequence[Mapping[str, Any]], *, book_type: Literal["xlsx", "csv"] = "xlsx") -> bytes:
  """reportToWorkbook: the file's bytes. CSV is single-sheet: the first one."""
  if not sheets:
    raise ValueError("reportToWorkbook: at least one sheet spec is required")

  bodies: list[list[list[Any]]] = []
  for sheet in sheets:
    map_row: Callable[[Any], Sequence[Any]] = sheet["map_row"]
    body = [list(map_row(row)) for row in sheet["rows"]]
    for mapped in body:
      if len(mapped) != len(sheet["columns"]):
        raise ValueError(f'reportToWorkbook: row length {len(mapped)} does not match column count {len(sheet["columns"])} on sheet "{sheet["name"]}"')
    bodies.append(body)
  if book_type == "csv":
    return _csv([c["header"] for c in sheets[0]["columns"]], sheets[0]["columns"], bodies[0])

  from openpyxl import Workbook
  from openpyxl.utils import get_column_letter

  workbook = Workbook()
  workbook.remove(workbook.active)
  for sheet, body in zip(sheets, bodies, strict=True):
    worksheet = workbook.create_sheet(sheet["name"][:31])
    for r, row in enumerate([[c["header"] for c in sheet["columns"]], *body], start=1):
      for c, value in enumerate(row, start=1):
        if value is None:
          continue
        cell = worksheet.cell(r, c)
        if isinstance(value, str):
          # Text stays text: openpyxl would read a leading "=" as a formula.
          cell.value = _ILLEGAL_XML.sub("", value)
          cell.data_type = "s"
        else:
          cell.value = value
        number_format = _NUMBER_FORMATS.get(sheet["columns"][c - 1].get("format"))
        if r > 1 and number_format:
          cell.number_format = number_format
    for c, column in enumerate(sheet["columns"], start=1):
      longest = max([len(column["header"]), *(_display_length(row[c - 1], column.get("format")) for row in body)])
      worksheet.column_dimensions[get_column_letter(c)].width = min(max(longest + 2, 8), 60)
    worksheet.freeze_panes = "A2"
  out = BytesIO()
  workbook.save(out)
  return out.getvalue()


def text_column(header: str) -> dict[str, Any]:
  return {"header": header, "format": "text"}


def currency_column(header: str) -> dict[str, Any]:
  return {"header": header, "format": "currency"}


def decimal_column(header: str) -> dict[str, Any]:
  return {"header": header, "format": "decimal"}


def date_column(header: str) -> dict[str, Any]:
  return {"header": header, "format": "date"}


def integer_column(header: str) -> dict[str, Any]:
  return {"header": header, "format": "integer"}


def percent_column(header: str) -> dict[str, Any]:
  return {"header": header, "format": "percent"}


def parse_cell_date(value: str) -> datetime | None:
  """parseCellDate: the date of a `date` cell; None, a blank cell, for an empty or unparseable string."""
  ms = js_date_parse_ms(value) if value else None
  return None if ms is None else datetime.fromtimestamp(ms / 1000, UTC).replace(tzinfo=None)


def slugify_company_name(name: str | None) -> str:
  """slugifyCompanyName: the company name in a download filename: lower case, åäö as aao, anything else a dash; "foretag"
  when nothing is left."""
  ascii_name = (name or "").lower().translate(str.maketrans({"å": "a", "ä": "a", "ö": "o", "é": "e", "è": "e", "ü": "u", "ß": "ss"}))
  return re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-") or "foretag"


def export_filename(slug: str, company_name: str | None, day: str, ext: str) -> str:
  """exportFilename: `<slug>-<companySlug>-<dateYYYYMMDD>.<ext>`."""
  return "-".join(filter(None, [slug, slugify_company_name(company_name), (day or "").replace("-", "")])) + f".{ext}"


def xlsx_filename(report_slug: str, company_name: str | None, period: str) -> str:
  """xlsxFilename."""
  return export_filename(report_slug, company_name, period, "xlsx")
