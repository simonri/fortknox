"""Reading an uploaded spreadsheet (port of src/lib/import/shared/workbook-reader.ts and of what SheetJS 0.20.3 did for
it): .xlsx, .xls, .ods, .csv, and the HTML tables and SpreadsheetML that banks save as .xls. A workbook is cells with a
value and the text the spreadsheet shows, which is what the register imports read (api.sie.shared.ssf formats it).

Differences from the original's plumbing, not its answers: Python's zipfile takes an entry's sizes from the central
directory, so withCentralDirectorySizes (a streaming writer's zeroed local headers) has no counterpart; .xlsb, .numbers,
BIFF3 and BIFF4 .xls, dBASE, DIF, RTF, Lotus 1-2-3 and SocialCalc files, which SheetJS read, are refused as unreadable
(docs/port/FOLLOWUPS.md).
"""

import datetime
import io
import math
import posixpath
import re
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal
from xml.etree import ElementTree

import xlrd

from api.common.zod import js_trim
from api.sie.shared import ssf
from api.sie.shared.encoding import decode_file_content

type CellKind = Literal["n", "s", "b", "e"]
type SheetValue = str | float | int | bool

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ERRORS = frozenset({"#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#GETTING_DATA", "#WTF?"})
_MAX_DENSE_CELLS = 5_000_000


class UnreadableWorkbookError(Exception):
  """The reader could not open the file: a broken or unsupported workbook, the file's problem and not a server fault.
  The message carries the reader's reason with every number and non-ASCII letter masked (the log redacts a message with
  a ten-digit run, and a reason naming a sheet would pass for a sentence written for the user). `code` is the registry
  answer (400, save it again as .xlsx or CSV); the bank file routes answer BANK_FILE_WORKBOOK_UNREADABLE."""

  code = "IMPORT_WORKBOOK_UNREADABLE"

  def __init__(self, cause: object) -> None:
    reason = re.sub(r"[^\x20-\x7e]", "?", re.sub(r"[0-9]+", "#", str(cause) or type(cause).__name__))[:80]
    super().__init__(f"The workbook could not be read: {reason}")


@dataclass(frozen=True, slots=True)
class Cell:
  kind: CellKind
  value: SheetValue
  shown: str
  fmt: str = ssf.GENERAL


@dataclass(slots=True)
class Sheet:
  """A sheet's cells by (row, column), and the range it says it uses: first row, first column, last row, last column."""

  cells: dict[tuple[int, int], Cell] = field(default_factory=dict)
  ref: tuple[int, int, int, int] | None = None

  def rows(self) -> Iterator[list[Cell | None]]:
    if self.ref is None:
      return
    first_row, first_column, last_row, last_column = self.ref
    for r in range(first_row, last_row + 1):
      yield [self.cells.get((r, c)) for c in range(first_column, last_column + 1)]

  @property
  def row_count(self) -> int:
    return 1 if self.ref is None else self.ref[2] - self.ref[0] + 1


@dataclass(slots=True)
class Workbook:
  sheets: dict[str, Sheet] = field(default_factory=dict)


def looks_like_markup(data: bytes) -> bool:
  """looksLikeMarkup: the bytes are markup (an HTML table or SpreadsheetML), which many banks call an Excel export."""
  start = 3 if data.startswith(b"\xef\xbb\xbf") else 0
  at = start
  while at < len(data) and at < 512 and data[at] in b" \t\n\r":
    at += 1
  return data[at : at + 1] == b"<"


# ── Cells ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _number_cell(value: float, fmt: str = ssf.GENERAL, *, date1904: bool = False) -> Cell:
  try:
    shown = ssf.format_number(fmt, value, date1904=date1904)
  except ssf.FormatError:
    shown = ssf.format_number(ssf.GENERAL, value)
  return Cell("n", value, shown, fmt)


def _text_cell(value: str, fmt: str = ssf.GENERAL) -> Cell:
  try:
    shown = ssf.format_text(fmt, value)
  except ssf.FormatError:
    shown = value
  return Cell("s", value, shown, fmt)


def _bool_cell(*, value: bool, fmt: str = ssf.GENERAL) -> Cell:
  return Cell("b", value, "TRUE" if value else "FALSE", fmt)


def _used_range(cells: Iterable[tuple[int, int]]) -> tuple[int, int, int, int] | None:
  keys = list(cells)
  if not keys:
    return None
  rows, columns = [r for r, _ in keys], [c for _, c in keys]
  return min(rows), min(columns), max(rows), max(columns)


def _bounded(sheet: Sheet) -> Sheet:
  """A declared range far larger than what the sheet holds (a formatted whole column) is cut to the cells."""
  if sheet.ref is not None:
    r0, c0, r1, c1 = sheet.ref
    if (r1 - r0 + 1) * (c1 - c0 + 1) > _MAX_DENSE_CELLS:
      sheet.ref = _used_range(sheet.cells)
  return sheet


def _date_serial(moment: datetime.datetime, *, date1904: bool = False) -> float:
  """datenum: a UTC moment as a spreadsheet date serial."""
  days = (moment - datetime.datetime(1899, 12, 30, tzinfo=datetime.UTC)).total_seconds() / 86400
  if date1904:
    days -= 1462
    return days - 1 if days < -1402 else days
  return days - 1 if days < 60 else days


def _iso_moment(text: str) -> datetime.datetime | None:
  try:
    moment = datetime.datetime.fromisoformat(text)
  except ValueError:
    return None
  return moment.replace(tzinfo=datetime.UTC) if moment.tzinfo is None else moment.astimezone(datetime.UTC)


def _as_float(text: str) -> float:
  """parseFloat."""
  match = re.match(r"\s*[+-]?(?:\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)", text)
  return float(match.group(0)) if match else math.nan


def _local(tag: str) -> str:
  return tag.rsplit("}", 1)[-1]


def _attributes(node: ElementTree.Element) -> dict[str, str]:
  return {_local(name): value for name, value in node.attrib.items()}


def _children(node: ElementTree.Element, name: str) -> Iterator[ElementTree.Element]:
  return (child for child in node if _local(child.tag) == name)


def _child(node: ElementTree.Element, name: str) -> ElementTree.Element | None:
  return next(_children(node, name), None)


# ── .xlsx ────────────────────────────────────────────────────────────────────────────────────────────────────────

_ESCAPED_CHAR = re.compile(r"_x([0-9A-Fa-f]{4})_")
_REFERENCE = re.compile(r"\$?([A-Z]{1,3})\$?([0-9]+)")


def _unescape(text: str) -> str:
  return _ESCAPED_CHAR.sub(lambda m: chr(int(m.group(1), 16)), text).replace("\r\n", "\n")


def _rich_text(node: ElementTree.Element) -> str:
  """A shared or inline string: its <t> runs, without the phonetic ones."""
  parts: list[str] = []

  def walk(parent: ElementTree.Element) -> None:
    for child in parent:
      name = _local(child.tag)
      if name == "t":
        parts.append(child.text or "")
      elif name != "rPh":
        walk(child)

  walk(node)
  return _unescape("".join(parts))


def _decode_reference(ref: str) -> tuple[int, int] | None:
  match = _REFERENCE.fullmatch(ref)
  if match is None:
    return None
  column = 0
  for char in match.group(1):
    column = column * 26 + ord(char) - 64
  return int(match.group(2)) - 1, column - 1


def _assert_entries_inflate(archive: zipfile.ZipFile) -> None:
  """assertZipEntriesInflate: every deflated entry inflates to the size and checksum the central directory declares, so a
  damaged part is refused and an entry that declares a small size and inflates large is never inflated whole."""
  for info in archive.infolist():
    if info.compress_type != zipfile.ZIP_DEFLATED:
      continue
    with archive.open(info) as entry:
      size = 0
      while chunk := entry.read(1 << 20):
        size += len(chunk)
    if size != info.file_size:
      raise zipfile.BadZipFile("a compressed part does not inflate to its declared size")


class _Package:
  """The parts of an .xlsx or .ods, by name whatever its case."""

  def __init__(self, archive: zipfile.ZipFile) -> None:
    self.archive = archive
    self.names = {name.lower().lstrip("/"): name for name in archive.namelist()}

  def has(self, name: str) -> bool:
    return name.lower().lstrip("/") in self.names

  def xml(self, name: str) -> ElementTree.Element:
    actual = self.names.get(name.lower().lstrip("/"))
    if actual is None:
      raise UnreadableWorkbookError(f"Cannot find file {name} in zip")
    return ElementTree.fromstring(self.archive.read(actual))

  def optional_xml(self, name: str | None) -> ElementTree.Element | None:
    return self.xml(name) if name and self.has(name) else None


def _read_xlsx(package: _Package) -> Workbook:
  types = {_attributes(n).get("ContentType", ""): _attributes(n).get("PartName", "") for n in package.xml("[Content_Types].xml") if _local(n.tag) == "Override"}

  def part(suffix: str) -> str | None:
    return next((name for kind, name in types.items() if kind.endswith(suffix)), None)

  workbook_path = (part(".sheet.main+xml") or part(".template.main+xml") or part("macroEnabled.main+xml") or "xl/workbook.xml").lstrip("/")
  book = package.xml(workbook_path)
  shared_node = package.optional_xml(part(".sharedStrings+xml") or "xl/sharedStrings.xml")
  shared = [_rich_text(node) for node in _children(shared_node, "si")] if shared_node is not None else []
  formats = _cell_formats(package.optional_xml(part(".styles+xml") or "xl/styles.xml"))
  properties = _child(book, "workbookPr")
  date1904 = properties is not None and _attributes(properties).get("date1904") in ("1", "true")

  folder = posixpath.dirname(workbook_path)
  relations = package.optional_xml(f"{folder}/_rels/{posixpath.basename(workbook_path)}.rels".lstrip("/"))
  targets = {_attributes(n).get("Id"): _attributes(n) for n in relations} if relations is not None else {}

  result = Workbook()
  sheets = _child(book, "sheets")
  for node in sheets if sheets is not None else ():
    attributes = _attributes(node)
    relation = targets.get(attributes.get("id"), {})
    target = relation.get("Target", "")
    path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
    if not target or not package.has(path):
      raise UnreadableWorkbookError("a sheet could not be parsed")
    is_worksheet = relation.get("Type", "").endswith("/worksheet")
    result.sheets[attributes.get("name", "")] = _read_worksheet(package.xml(path), shared, formats, date1904=date1904) if is_worksheet else Sheet()
  if not result.sheets:
    raise UnreadableWorkbookError("Could not find workbook")
  return result


def _cell_formats(styles: ElementTree.Element | None) -> list[str]:
  """The number format of each cell style, by the style's index."""
  if styles is None:
    return []
  custom: dict[int, str] = {}
  number_formats = _child(styles, "numFmts")
  for node in number_formats if number_formats is not None else ():
    attributes = _attributes(node)
    code = _ESCAPED_CHAR.sub(lambda m: chr(int(m.group(1), 16)), attributes.get("formatCode", ""))
    custom[int(attributes.get("numFmtId", "0"))] = {"d.m": "d\\.m"}.get(code, code)
  cell_styles = _child(styles, "cellXfs")
  return [ssf.format_by_id(int(_attributes(node).get("numFmtId", "0")), custom) for node in cell_styles] if cell_styles is not None else []


def _read_worksheet(root: ElementTree.Element, shared: list[str], formats: list[str], *, date1904: bool) -> Sheet:
  sheet = Sheet()
  used_rows: list[int] = []
  columns: list[int] = []
  data = _child(root, "sheetData")
  row_number = 0
  for row in _children(data, "row") if data is not None else ():
    declared = row.get("r")
    row_number = int(declared) if declared else row_number + 1
    used_rows.append(row_number - 1)
    column = -1
    for node in _children(row, "c"):
      place = _decode_reference(node.get("r", ""))
      column = place[1] if place else column + 1
      style = node.get("s")
      fmt = formats[int(style)] if style and int(style) < len(formats) else ssf.GENERAL
      cell = _read_cell(node, shared, fmt, date1904=date1904)
      if cell is not None:
        columns.append(column)
        sheet.cells[(row_number - 1, column)] = cell

  dimension = _child(root, "dimension")
  first, _, last = (dimension.get("ref", "") if dimension is not None else "").partition(":")
  start, end = _decode_reference(first), _decode_reference(last)
  if start and end and start[0] <= end[0] and start[1] <= end[1]:
    sheet.ref = (*start, *end)
  elif used_rows and columns:
    sheet.ref = (min(used_rows), min(columns), max(used_rows), max(columns))
  return _bounded(sheet)


def _read_cell(node: ElementTree.Element, shared: list[str], fmt: str, *, date1904: bool) -> Cell | None:
  kind = node.get("t")
  value_node = _child(node, "v")
  raw = _unescape(value_node.text or "") if value_node is not None and value_node.text else None
  if kind == "inlineStr":
    inline = _child(node, "is")
    return _text_cell(_rich_text(inline) if inline is not None else "", fmt)
  if kind == "str":
    return _text_cell(raw or "", fmt)
  if raw is None:
    return None
  if kind == "s":
    return _text_cell(shared[int(raw)], fmt)
  if kind == "b":
    return _bool_cell(value=raw in ("1", "true"), fmt=fmt)
  if kind == "e":
    return Cell("e", raw, raw, fmt)
  if kind == "d":
    moment = _iso_moment(raw)
    return _number_cell(_date_serial(moment, date1904=date1904), fmt, date1904=date1904) if moment else _text_cell(raw, fmt)
  return _number_cell(_as_float(raw), fmt, date1904=date1904)


# ── .xls ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _read_xls(data: bytes) -> Workbook:
  book = xlrd.open_workbook(file_contents=data, formatting_info=True, logfile=io.StringIO())
  result = Workbook()
  for source in book.sheets():
    sheet = Sheet()
    used: list[tuple[int, int]] = []
    for r in range(source.nrows):
      for c in range(source.row_len(r)):
        found = source.cell(r, c)
        if found.ctype == xlrd.XL_CELL_EMPTY:
          continue
        used.append((r, c))
        code = book.format_map.get(book.xf_list[found.xf_index].format_key) if found.xf_index is not None else None
        fmt = (code.format_str if code else "") or ssf.GENERAL
        cell = _xls_cell(found.ctype, found.value, fmt, date1904=book.datemode == 1)
        if cell is not None:
          sheet.cells[(r, c)] = cell
    sheet.ref = _used_range(used)
    result.sheets[source.name] = sheet
  if not result.sheets:
    raise UnreadableWorkbookError("no worksheet in the file")
  return result


def _xls_cell(kind: int, value: Any, fmt: str, *, date1904: bool) -> Cell | None:
  if kind == xlrd.XL_CELL_TEXT:
    return _text_cell(value, fmt)
  if kind in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
    return _number_cell(float(value), fmt, date1904=date1904)
  if kind == xlrd.XL_CELL_BOOLEAN:
    return _bool_cell(value=bool(value), fmt=fmt)
  if kind == xlrd.XL_CELL_ERROR:
    text = xlrd.error_text_from_code.get(value, "#N/A")
    return Cell("e", text, text, fmt)
  return None


# ── .ods ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_ISO_DURATION = re.compile(r"P(?:([0-9.]+)D)?T(?:([0-9.]+)H)?(?:([0-9.]+)M)?(?:([0-9.]+)S)?")


_KEPT = {"\ue000": " ", "\ue001": "\t", "\ue002": "\n"}


def _ods_text(node: ElementTree.Element) -> str:
  """A paragraph's text: its own white space collapses, what <text:s>, <text:tab> and <text:line-break> spell out stays."""

  def walk(parent: ElementTree.Element) -> str:
    parts = [parent.text or ""]
    for child in parent:
      name = _local(child.tag)
      if name == "s":
        parts.append("\ue000" * int(_attributes(child).get("c", "1")))
      elif name in ("tab", "line-break"):
        parts.append("\ue001" if name == "tab" else "\ue002")
      elif name != "annotation":
        parts.append(walk(child))
      parts.append(child.tail or "")
    return "".join(parts)

  text = re.sub(r"[\t\r\n ]+", " ", walk(node)).strip(" ")
  return _ESCAPED_CHAR.sub(lambda m: chr(int(m.group(1), 16)), re.sub("[\ue000-\ue002]", lambda m: _KEPT[m.group(0)], text))


def _ods_cell(node: ElementTree.Element) -> Cell | None:
  attributes = _attributes(node)
  paragraphs = [_ods_text(p) for p in _children(node, "p")]
  text = "\n".join(paragraphs)
  kind = attributes.get("value-type", "string")
  if kind == "string":
    if not paragraphs and "string-value" not in attributes:
      return None
    return _text_cell(attributes.get("string-value", text))
  if text in _ERRORS:
    return Cell("e", text, text)
  if kind == "boolean":
    return Cell("b", attributes.get("boolean-value") == "true", text or attributes.get("boolean-value", "").upper())
  if kind == "date":
    moment = _iso_moment(attributes.get("date-value", ""))
    cell = _number_cell(_date_serial(moment) if moment else math.nan, "m/d/yy")
  elif kind == "time":
    match = _ISO_DURATION.match(attributes.get("time-value", ""))
    days, hours, minutes, seconds = (int(float(part or 0)) for part in match.groups()) if match else (0, 0, 0, 0)
    cell = _number_cell((((days * 24 + hours) * 60 + minutes) * 60 + seconds) / 86400, "HH:MM:SS")
  else:
    cell = _number_cell(_as_float(attributes.get("value", "")))
  return Cell(cell.kind, cell.value, text or cell.shown, cell.fmt)


def _ods_rows(node: ElementTree.Element) -> Iterator[ElementTree.Element]:
  for child in node:
    name = _local(child.tag)
    if name == "table-row":
      yield child
    elif name in ("table-rows", "table-header-rows", "table-row-group"):
      yield from _ods_rows(child)


def _read_ods(content: ElementTree.Element) -> Workbook:
  """The sheets of an .ods file's content.xml, or of a flat OpenDocument file (.fods), whose root holds the same tables."""
  result = Workbook()
  for table in content.iter():
    if _local(table.tag) != "table":
      continue
    sheet = Sheet()
    r = 0
    for row in _ods_rows(table):
      repeated_rows = int(_attributes(row).get("number-rows-repeated", "1"))
      c = 0
      found: list[tuple[int, Cell]] = []
      for node in row:
        if _local(node.tag) not in ("table-cell", "covered-table-cell"):
          continue
        repeated = int(_attributes(node).get("number-columns-repeated", "1"))
        cell = _ods_cell(node)
        if cell is not None:
          found += [(c + i, cell) for i in range(repeated)]
        c += repeated
      if found:
        for i in range(repeated_rows):
          sheet.cells.update({(r + i, column): cell for column, cell in found})
      r += repeated_rows
    sheet.ref = _used_range(sheet.cells)
    result.sheets[_attributes(table).get("name", "")] = sheet
  if not result.sheets:
    raise UnreadableWorkbookError("no sheet in the OpenDocument file")
  return result


# ── Text: CSV, an HTML table, SpreadsheetML ──────────────────────────────────────────────────────────────────────

_SEPARATORS = ("|", ";", "\t", ",")  # Ascending preference on equal counts.


def _guess_separator(text: str) -> str:
  counts = dict.fromkeys(_SEPARATORS, 0)
  quoted = False
  for char in text[:1024]:
    if char == '"':
      quoted = not quoted
    elif not quoted and char in counts:
      counts[char] += 1
  return max(reversed(_SEPARATORS), key=lambda s: counts[s])


def _read_delimited(text: str, *, raw: bool) -> Workbook:
  """dsv_to_sheet: a delimited text file. Every cell keeps the text the file holds."""
  separator = ""
  if text.startswith("sep=") and text[5:6] in ("\r", "\n"):
    separator = text[4]
    text = text[7 if text[5:7] == "\r\n" else 6 :]
  separator = separator or _guess_separator(text)
  sheet = Sheet()
  r = c = last_row = last_column = start = at = 0
  quoted = False
  while at <= len(text):
    char = text[at] if at < len(text) else ""
    if char == '"' and text[start : start + 1] == '"':
      quoted = not quoted
    elif (char == "" and at > start) or (char in (separator, "\r", "\n") and char and not quoted):
      cell = _delimited_cell(text[start:at], raw=raw)
      if cell is not None:
        sheet.cells[(r, c)] = cell
      last_row, last_column = max(last_row, r), max(last_column, c)
      if char == "\r" and text[at + 1 : at + 2] == "\n":
        at += 1
      start = at + 1
      if char == separator:
        c += 1
      else:
        r, c = r + 1, 0
    at += 1
  sheet.ref = (0, 0, last_row, last_column)
  return Workbook({"Sheet1": sheet})


def _delimited_cell(text: str, *, raw: bool) -> Cell | None:
  text = text.removesuffix("\r")
  if len(text) > 1 and text.startswith('"') and text.endswith('"'):
    text = text[1:-1].replace('""', '"')
  elif text == '"':
    text = ""
  if not text:
    return None
  if text in _ERRORS and not raw:
    return Cell("e", text, text)
  value = text[2:-1].replace('""', '"') if not raw and len(text) > 2 and text.startswith('="') and text.endswith('"') else text
  return Cell("s", value, text)


_HTML_ENTITIES = (("nbsp", " "), ("middot", "·"), ("quot", '"'), ("apos", "'"), ("gt", ">"), ("lt", "<"), ("amp", "&"))


def _html_text(markup: str) -> str:
  """htmldecode: a table cell's text."""
  text = re.sub(r">\s+", ">", markup.strip("\t\n\r "))
  text = re.sub(r"[\t\n\r ]+", " ", re.sub(r"\b\s+<", "<", text))
  text = re.sub(r"<[^<>]*>", "", re.sub(r"<\s*[bB][rR]\s*/?>", "\n", text))
  for name, char in _HTML_ENTITIES:
    text = re.sub(f"&{name};", char, text, flags=re.IGNORECASE)
  return text


def _span(tag: str, name: str) -> int:
  match = re.search(rf"\b{name}\s*=\s*[\"']?(\d+)", tag, re.IGNORECASE)
  return max(int(match.group(1)), 1) if match else 1


def _read_html_table(markup: str, *, raw: bool) -> Sheet:
  sheet = Sheet()
  spans: list[tuple[int, int, int, int]] = []
  used: list[tuple[int, int]] = []
  r = -1
  c = 0
  for piece in re.split(r"(<tr[^<>]*>)", markup, flags=re.IGNORECASE):
    if piece[:3].lower() == "<tr":
      r, c = r + 1, 0
      continue
    if js_trim(piece)[:3].lower() not in ("<td", "<th"):
      continue
    for source in re.split(r"</t[dh]>", js_trim(piece), flags=re.IGNORECASE):
      cell = js_trim(source)
      if not re.search(r"<t[dh]", cell, re.IGNORECASE):
        continue
      while span := next((s for s in spans if s[1] == c and s[0] < r <= s[2]), None):
        c = span[3] + 1
      tag = cell[: cell.find(">")]
      across, down = _span(tag, "colspan"), _span(tag, "rowspan")
      if across > 1 or down > 1:
        spans.append((r, c, r + down - 1, c + across - 1))
      inner = cell
      while inner.startswith("<") and ">" in inner:
        inner = inner[inner.index(">") + 1 :]
      if inner:
        used.append((r, c))
        text = _html_text(inner)
        if text:
          sheet.cells[(r, c)] = Cell("e" if text in _ERRORS and not raw else "s", text, text)
      c += across
  sheet.ref = _used_range(used)
  return sheet


_XMLSS_FORMATS = {
  "General Number": ssf.GENERAL,
  "General Date": ssf.FORMATS[22],
  "Long Date": "dddd, mmmm dd, yyyy",
  "Medium Date": ssf.FORMATS[15],
  "Short Date": ssf.FORMATS[14],
  "Long Time": ssf.FORMATS[19],
  "Medium Time": ssf.FORMATS[18],
  "Short Time": ssf.FORMATS[20],
  "Currency": '"$"#,##0.00_);[Red]\\("$"#,##0.00\\)',
  "Fixed": ssf.FORMATS[2],
  "Standard": ssf.FORMATS[4],
  "Percent": ssf.FORMATS[10],
  "Scientific": ssf.FORMATS[11],
  "Yes/No": '"Yes";"Yes";"No";@',
  "True/False": '"True";"True";"False";@',
  "On/Off": '"Yes";"Yes";"No";@',
}


def _read_xml(text: str) -> Workbook:
  root = ElementTree.fromstring(re.sub(r"\A\s*<\?xml.*?\?>", "", text, count=1, flags=re.DOTALL))
  return _read_ods(root) if _local(root.tag) == "document" else _read_xmlss(root)


def _read_xmlss(root: ElementTree.Element) -> Workbook:
  """SpreadsheetML 2003, what an "XML Spreadsheet" export saves as .xls."""
  styles: dict[str, tuple[str | None, str | None]] = {}
  for node in root.iter():
    if _local(node.tag) == "Style":
      number_format = _child(node, "NumberFormat")
      code = _attributes(number_format).get("Format") if number_format is not None else None
      styles[_attributes(node).get("ID", "")] = (_XMLSS_FORMATS.get(code, code) if code else None, _attributes(node).get("Parent"))

  def format_of(style: str | None) -> str:
    fmt = ssf.GENERAL
    seen: set[str] = set()
    while style in styles and style not in seen:
      seen.add(style)
      own, style = styles[style]
      fmt = own or fmt
    return fmt

  result = Workbook()
  for worksheet in _children(root, "Worksheet"):
    sheet = Sheet()
    table = _child(worksheet, "Table")
    r = -1
    used: list[tuple[int, int]] = []
    for row in _children(table, "Row") if table is not None else ():
      row_attributes = _attributes(row)
      r = int(row_attributes["Index"]) - 1 if "Index" in row_attributes else r + 1
      c = 0
      for node in _children(row, "Cell"):
        attributes = _attributes(node)
        c = int(attributes["Index"]) - 1 if "Index" in attributes else c
        used.append((r, c))
        data = _child(node, "Data")
        cell = _xmlss_cell(data, format_of(attributes.get("StyleID") or row_attributes.get("StyleID"))) if data is not None else None
        if cell is not None:
          sheet.cells[(r, c)] = cell
        c += 1 + int(attributes.get("MergeAcross", "0"))
    sheet.ref = _used_range(used)
    result.sheets[_attributes(worksheet).get("Name", "")] = sheet
  if not result.sheets:
    raise UnreadableWorkbookError("no worksheet in the XML")
  return result


def _xmlss_cell(data: ElementTree.Element, fmt: str) -> Cell | None:
  text = "".join(data.itertext())
  kind = _attributes(data).get("Type")
  if kind == "Number":
    return _number_cell(_as_float(text), fmt)
  if kind == "DateTime":
    moment = _iso_moment(js_trim(text))
    if moment is None:
      return _text_cell(text, fmt)
    return _number_cell(_date_serial(moment), "yyyy-mm-dd" if fmt == ssf.GENERAL else fmt)
  if kind == "Boolean":
    return _bool_cell(value=text in ("1", "true"), fmt=fmt)
  if kind == "Error":
    return Cell("e", text, text, fmt)
  return _text_cell(text, fmt) if text else None


def _read_text(text: str, *, raw: bool) -> Workbook:
  stripped = text.lstrip("\n\r ")
  if not stripped.startswith("<"):
    return _read_delimited(text, raw=raw)
  opening = re.sub(r'".*?"', "", stripped[:1024].lower())
  if "<?xml" in opening or not re.search(r"<(?:html|table|head|meta|script|style|div)", opening):
    return _read_xml(stripped)
  markup = re.sub(r"<!--.*?-->", "", stripped, flags=re.DOTALL)
  tables = re.findall(r"<table.*?</table\s*>", markup, re.IGNORECASE | re.DOTALL)
  if not tables:
    raise UnreadableWorkbookError("Invalid HTML: could not find <table>")
  return Workbook({f"Sheet{i}": _read_html_table(table, raw=raw) for i, table in enumerate(tables, 1)})


# ── Entry points ─────────────────────────────────────────────────────────────────────────────────────────────────


_DBASE_VERSIONS = b"\x02\x03\x30\x31\x83\x8b\x8c\xf5"


def _unsupported_format(data: bytes) -> str | None:
  """A file that is no text but would read as one: an image, which SheetJS refused by its first bytes (readSync), or a format
  it read and this reader does not."""
  if data.startswith(b"\x89PNG"):
    return "PNG Image File is not a spreadsheet"
  if data.startswith(b"II*\x00"):
    return "TIFF Image File is not a spreadsheet"
  if data.startswith((b"\x08\xe7", b"\x0c\xec", b"\x0c\xed")):
    return "Unsupported Multiplan file"
  if data.startswith(b"{\\rt"):
    return "Unsupported RTF file"
  if data.startswith(b"TABL"):
    return "Unsupported DIF file"
  if data.startswith(b"socialcalc:version"):
    return "Unsupported SocialCalc file"
  head = data[:4]
  if len(head) == 4:
    if head == b"\xff\x00\x02\x00" or (head[:2] == b"\x00\x00" and ((head[2] >= 2 and head[3] == 0) or (head[2] == 0 and head[3] in (8, 9)))):
      return "Unsupported Lotus file"
    if head[0] in b"\x03\x83\x8b\x8c" or (head[0] in _DBASE_VERSIONS and head[2] <= 12 and head[3] <= 31):
      return "Unsupported dBASE file"
  return None


def _read_binary(data: bytes, *, raw: bool) -> Workbook:
  if data[:2] == b"PK" and data[2:3] < b"\x09" and data[3:4] < b"\x09" and len(data) >= 4:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      _assert_entries_inflate(archive)
      package = _Package(archive)
      return _read_ods(package.xml("content.xml")) if package.has("META-INF/manifest.xml") else _read_xlsx(package)
  if data.startswith(_OLE2_MAGIC) or (data[:1] == b"\x09" and data[1:2] <= b"\x08"):
    return _read_xls(data)
  if data.startswith(b"\xff\xfe"):
    return _read_text(data[2:].decode("utf-16-le", "replace"), raw=raw)
  if data.startswith(b"\xef\xbb\xbf"):
    return _read_text(data[3:].decode("utf-8", "replace"), raw=raw)
  if (unsupported := _unsupported_format(data)) is not None:
    raise UnreadableWorkbookError(unsupported)
  return _read_text(data.decode("latin-1"), raw=raw)


def read_workbook(data: bytes, filename: str, *, raw: bool = False) -> Workbook:
  """readWorkbookFromBuffer: the workbook in an uploaded file, a CSV or markup file decoded with its own encoding (UTF-8,
  UTF-16 or Windows-1252). `raw` keeps text that looks like something else ('#N/A', '="007"') as the file has it.
  UnreadableWorkbookError for a file the reader cannot open."""
  extension = filename.lower().rsplit(".", 1)[-1]
  try:
    if extension == "csv" or looks_like_markup(data):
      return _read_text(decode_file_content(data), raw=raw)
    return _read_binary(data, raw=raw)
  except UnreadableWorkbookError:
    raise
  except Exception as err:
    raise UnreadableWorkbookError(err) from err


def _largest_sheet(workbook: Workbook) -> str:
  """The sheet with the most rows, the first on a tie: the header sheet is not always the first one."""
  return max(workbook.sheets, key=lambda name: workbook.sheets[name].row_count)


@dataclass(frozen=True, slots=True)
class BestSheet[T]:
  sheet_name: str
  rows: list[list[T]]


def read_best_sheet(data: bytes, filename: str) -> BestSheet[str]:
  """readBestSheet: the largest sheet as the text the spreadsheet shows, header row included, '' for an empty cell."""
  workbook = read_workbook(data, filename)
  name = _largest_sheet(workbook)
  return BestSheet(name, [[cell.shown if cell and cell.kind != "e" else "" for cell in row] for row in workbook.sheets[name].rows()])


def read_best_sheet_values(data: bytes, filename: str) -> BestSheet[SheetValue]:
  """readBestSheetValues: the same sheet with each cell's value: a number stays a number and a date its serial, since the
  text of a cell formatted `#,##0` is "12,000", which a Swedish amount reader takes for 12,00."""
  workbook = read_workbook(data, filename, raw=True)
  name = _largest_sheet(workbook)

  def value(cell: Cell | None) -> SheetValue:
    if cell is None or cell.kind == "e":
      return ""
    if isinstance(cell.value, float) and cell.value.is_integer():
      return int(cell.value)
    return cell.value

  return BestSheet(name, [[value(cell) for cell in row] for row in workbook.sheets[name].rows()])
