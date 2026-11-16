"""Office, OpenDocument and CSV files, converted to Markdown locally: one page, no boxes (port of
src/lib/documents/read/office.ts).

AnyDoc (@firecrawl/anydoc) becomes python-docx, openpyxl and odfpy (npm_deps.csv), with the presentation slides read
from their XML by the standard library and CSV by the csv module. As AnyDoc did, the format is told from the bytes,
not from the declared type. The Markdown is this port's (headings, paragraphs, pipe tables), not AnyDoc's byte for
byte: it is page text for search and for the model, never shown as a file. The legacy binary formats (.doc, .xls,
.ppt) and RTF have no reader here and fail as an ordinary read failure, stamped on the document (DECISIONS,
documents.api.03; FOLLOWUPS).

A reader library that cannot be imported is ReaderUnavailableError: the document stays unread for the next run.
"""

import csv
import importlib
import io
import re
import zipfile
from typing import Any
from xml.etree import ElementTree

import anyio

from api.common.zod import js_trim
from api.documents.read.types import ReaderUnavailableError, ReadPage

_import_module = importlib.import_module


def _load(name: str) -> Any:
  try:
    return _import_module(name)
  except Exception as err:
    raise ReaderUnavailableError("office", err) from err


def _cell(value: Any) -> str:
  if value is None:
    return ""
  return " ".join(str(value).split()).replace("|", "\\|")


def _table(rows: list[list[str]]) -> str:
  rows = [r for r in rows if any(c for c in r)]
  if not rows:
    return ""
  width = max(len(r) for r in rows)
  padded = [r + [""] * (width - len(r)) for r in rows]
  lines = ["| " + " | ".join(padded[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
  lines += ["| " + " | ".join(r) + " |" for r in padded[1:]]
  return "\n".join(lines)


_HEADING_RE = re.compile(r"^Heading (\d)$")


def _docx(data: bytes) -> str:
  docx = _load("docx")
  table_type = _load("docx.table").Table
  document = docx.Document(io.BytesIO(data))
  blocks: list[str] = []
  for block in document.iter_inner_content():
    if isinstance(block, table_type):
      blocks.append(_table([[_cell(c.text) for c in row.cells] for row in block.rows]))
      continue
    text = js_trim(block.text)
    if not text:
      continue
    style = block.style.name if block.style is not None else ""
    heading = _HEADING_RE.match(style or "")
    if style == "Title":
      blocks.append(f"# {text}")
    elif heading:
      blocks.append(f"{'#' * min(6, int(heading.group(1)))} {text}")
    else:
      blocks.append(text)
  return "\n\n".join(b for b in blocks if b)


def _xlsx(data: bytes) -> str:
  openpyxl = _load("openpyxl")
  workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
  try:
    blocks: list[str] = []
    for sheet in workbook.worksheets:
      table = _table([[_cell(v) for v in row] for row in sheet.iter_rows(values_only=True)])
      if table:
        blocks.append(f"## {sheet.title}\n\n{table}")
    return "\n\n".join(blocks)
  finally:
    workbook.close()


_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_SLIDE_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")


def _pptx(archive: zipfile.ZipFile) -> str:
  slides = sorted((int(m.group(1)), name) for name in archive.namelist() if (m := _SLIDE_RE.match(name)))
  blocks: list[str] = []
  for number, name in slides:
    root = ElementTree.fromstring(archive.read(name))
    paragraphs = [js_trim("".join(t.text or "" for t in p.iter(f"{_A}t"))) for p in root.iter(f"{_A}p")]
    text = "\n".join(p for p in paragraphs if p)
    if text:
      blocks.append(f"## Slide {number}\n\n{text}")
  return "\n\n".join(blocks)


def _odf(data: bytes) -> str:
  opendocument = _load("odf.opendocument")
  textns = _load("odf.namespaces").TEXTNS
  odf_table = _load("odf.table")
  teletype = _load("odf.teletype")
  document = opendocument.load(io.BytesIO(data))
  blocks: list[str] = []
  spreadsheet = getattr(document, "spreadsheet", None)
  tables = spreadsheet.getElementsByType(odf_table.Table) if spreadsheet is not None else []
  if tables:
    for table in tables:
      rows = [[_cell(teletype.extractText(c)) for c in row.getElementsByType(odf_table.TableCell)] for row in table.getElementsByType(odf_table.TableRow)]
      rendered = _table(rows)
      if rendered:
        blocks.append(f"## {table.getAttribute('name')}\n\n{rendered}")
    return "\n\n".join(blocks)
  for node in _walk(document.body):
    tag = getattr(node, "qname", None)
    if tag == (textns, "h"):
      text = js_trim(teletype.extractText(node))
      if text:
        level = node.getAttribute("outlinelevel") or "1"
        blocks.append(f"{'#' * min(6, int(level))} {text}")
    elif tag == (textns, "p"):
      text = js_trim(teletype.extractText(node))
      if text:
        blocks.append(text)
  return "\n\n".join(blocks)


_TEXTNS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"


def _walk(node: Any) -> Any:
  """Headings and paragraphs in document order, not descending into a paragraph (its spans are its text)."""
  for child in node.childNodes:
    tag = getattr(child, "qname", None)
    if tag is not None and tag[0] == _TEXTNS and tag[1] in ("h", "p"):
      yield child
    else:
      yield from _walk(child)


def _csv(data: bytes) -> str:
  text = data.decode("utf-8-sig", errors="replace")
  try:
    dialect: Any = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
  except csv.Error:
    dialect = csv.excel
  return _table([[_cell(c) for c in row] for row in csv.reader(io.StringIO(text), dialect)])


_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _to_markdown(data: bytes) -> str:
  if data.startswith(_OLE_MAGIC):
    raise ValueError("office: legacy binary Office files (.doc, .xls, .ppt) are not read here")
  if data.lstrip().startswith(b"{\\rtf"):
    raise ValueError("office: RTF is not read here")
  if data.startswith(b"PK"):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      names = set(archive.namelist())
      if "word/document.xml" in names:
        return _docx(data)
      if "xl/workbook.xml" in names:
        return _xlsx(data)
      if "ppt/presentation.xml" in names:
        return _pptx(archive)
      if "mimetype" in names and archive.read("mimetype").startswith(b"application/vnd.oasis.opendocument"):
        return _odf(data)
    raise ValueError("office: unknown archive format")
  return _csv(data)


async def read_office_document(data: bytes) -> list[ReadPage]:
  # The libraries load lazily, as AnyDoc did, so a missing one is about the environment, not the document.
  for name in ("docx", "openpyxl", "odf.opendocument"):
    _load(name)
  md = js_trim(await anyio.to_thread.run_sync(_to_markdown, data))
  if not md:
    return []
  return [ReadPage(page_no=1, text=md, reader="office", has_text_layer=True)]
