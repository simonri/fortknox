"""Office, OpenDocument, RTF and CSV files, converted to Markdown locally: one page, no boxes (port of
src/lib/documents/read/office.ts).

AnyDoc (@firecrawl/anydoc) becomes python-docx, openpyxl and odfpy (npm_deps.csv), with the presentation slides read
from their XML by the standard library. The legacy binary formats AnyDoc also read are read here too: .xls by xlrd,
.doc (its piece table) and .ppt (its text atoms, slide by slide) from the OLE container olefile opens, and RTF by a
control-word stripper (DECISIONS, documents.api.03). As AnyDoc did, the format is told from the bytes' signature
(OLE, RTF at byte 0, a PDF or a ZIP package, EPUB included), not from the declared type, except for CSV, which has no
signature: a text/csv document is named CSV, as office.ts names it to AnyDoc, and read into one pipe table. Other
content with no format signature is refused with AnyDoc's own message. The Markdown is this port's (headings,
paragraphs, pipe tables), not AnyDoc's byte for byte: it is page text for search and for the model, never shown as a file.

A reader library that cannot be imported is ReaderUnavailableError: the document stays unread for the next run.
"""

import codecs
import importlib
import io
import posixpath
import re
import struct
import zipfile
from collections.abc import Iterator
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


# AnyDoc's refusal of bytes it cannot place: CSV and plain text have no signature, so toMarkdownBytes without a
# format (as office.ts called it) threw this for them, and for anything else unrecognised.
UNRECOGNIZED_CONTENT = "unsupported input: unrecognized file content: name the format explicitly"


# ── The legacy binary formats (OLE compound files) and RTF ──────────────────────────────────────────────────────────

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Word's special characters: a line break inside a paragraph, page and section breaks as paragraph ends, the
# non-breaking and soft hyphens, and the anchors of pictures, footnotes and comments (no text of their own).
_WORD_CHARS = {0x0B: "\n", 0x0C: "\r", 0x0E: "\r", 0x1E: "-", 0x1F: None, 0x01: None, 0x02: None, 0x05: None, 0x08: None}


def _word_text_to_markdown(text: str) -> str:
  """Word's text stream (also what the RTF stripper writes) as Markdown: \\r ends a paragraph, \\x07 ends a table cell
  and a second \\x07 right after one ends the row. A field (\\x13 code \\x14 result \\x15) keeps only its result."""
  kept: list[str] = []
  fields: list[bool] = []  # per open field: whether its result is showing yet
  for ch in text:
    if ch == "\x13":
      fields.append(False)
    elif ch == "\x14":
      if fields:
        fields[-1] = True
    elif ch == "\x15":
      if fields:
        fields.pop()
    elif all(fields):
      kept.append(ch)
  flat = "".join(kept).translate(_WORD_CHARS)

  blocks: list[str] = []
  rows: list[list[str]] = []
  cells: list[str] = []
  paragraphs: list[str] = []  # the paragraphs since the last cell end; the last ones may be a cell's
  buf: list[str] = []
  after_cell = False

  def flush_table() -> None:
    if rows:
      blocks.append(_table(rows))
      rows.clear()

  for token in re.split(r"([\r\x07])", flat):
    if token == "\r":
      if rows and not cells:
        flush_table()
      paragraphs.append("".join(buf))
      buf = []
      after_cell = False
    elif token == "\x07":
      if after_cell and not buf and not paragraphs:
        rows.append(cells)
        cells = []
        after_cell = False
        continue
      if not cells and not rows:
        # The paragraphs before a table's first cell are taken as ordinary ones: the stream does not say where the
        # table starts, and a first cell of several paragraphs is rarer than a paragraph above a table.
        blocks.extend(js_trim(p) for p in paragraphs)
        paragraphs = []
      cells.append(_cell(" ".join(t for p in [*paragraphs, "".join(buf)] if (t := js_trim(p)))))
      paragraphs = []
      buf = []
      after_cell = True
    elif token:
      buf.append(token)
      after_cell = False
  if cells:
    rows.append(cells)
  flush_table()
  blocks.extend(js_trim(p) for p in [*paragraphs, "".join(buf)])
  return "\n\n".join(b for b in blocks if b)


_FIB_IDENT = 0xA5EC
_NFIB_WORD97 = 0xC1


def _doc_text(word_document: bytes, table: bytes | None) -> str:
  """The main document text of a Word 97-2003 file, from its piece table (the CLX in the table stream)."""
  ident, nfib = struct.unpack_from("<HH", word_document, 0)
  if ident != _FIB_IDENT:
    raise ValueError("office: not a Word 97-2003 document")
  if nfib < _NFIB_WORD97:
    raise ValueError("office: Word 95 and older documents cannot be read")
  flags = struct.unpack_from("<H", word_document, 0x0A)[0]
  if flags & 0x0100:
    raise ValueError("office: the Word document is encrypted")
  if table is None:
    raise ValueError("office: the Word document has no table stream")
  # FIB: 32 bytes of base, then the counted blocks fibRgW (csw words), fibRgLw (cslw longs) and fibRgFcLcb.
  csw = struct.unpack_from("<H", word_document, 32)[0]
  rg_lw = 34 + csw * 2 + 2
  cslw = struct.unpack_from("<H", word_document, rg_lw - 2)[0]
  rg_fc_lcb = rg_lw + cslw * 4 + 2
  ccp_text = struct.unpack_from("<I", word_document, rg_lw + 3 * 4)[0]
  fc_clx, lcb_clx = struct.unpack_from("<II", word_document, rg_fc_lcb + 33 * 8)
  clx = table[fc_clx : fc_clx + lcb_clx]
  at = 0
  while at < len(clx) and clx[at] == 0x01:  # Prc: formatting, skipped
    at += 3 + struct.unpack_from("<h", clx, at + 1)[0]
  if at >= len(clx) or clx[at] != 0x02:
    raise ValueError("office: the Word document has no piece table")
  plc = clx[at + 5 : at + 5 + struct.unpack_from("<I", clx, at + 1)[0]]
  count = (len(plc) - 4) // 12
  cps = struct.unpack_from(f"<{count + 1}I", plc, 0)
  out: list[str] = []
  for i in range(count):
    start, end = cps[i], min(cps[i + 1], ccp_text)
    if start >= end:
      break
    fc = struct.unpack_from("<I", plc, (count + 1) * 4 + i * 8 + 2)[0]
    if fc & 0x40000000:
      # Compressed: one byte a character, cp1252, at half the stated offset.
      offset = (fc & 0x3FFFFFFF) // 2
      out.append(word_document[offset : offset + end - start].decode("cp1252", errors="replace"))
    else:
      out.append(word_document[fc : fc + 2 * (end - start)].decode("utf-16-le", errors="replace"))
  return "".join(out)


def _doc(ole: Any) -> str:
  word_document: bytes = ole.openstream("WordDocument").read()
  flags = struct.unpack_from("<H", word_document, 0x0A)[0] if len(word_document) >= 0x0C else 0
  name = "1Table" if flags & 0x0200 else "0Table"
  table: bytes | None = ole.openstream(name).read() if ole.exists(name) else None
  return _word_text_to_markdown(_doc_text(word_document, table))


def _xls_value(xlrd: Any, book: Any, cell: Any) -> str:
  kind, value = cell.ctype, cell.value
  if kind in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
    return ""
  if kind == xlrd.XL_CELL_NUMBER:
    return _cell(int(value) if float(value).is_integer() else value)
  if kind == xlrd.XL_CELL_DATE:
    try:
      return _cell(xlrd.xldate_as_datetime(value, book.datemode))
    except Exception:
      return _cell(value)
  if kind == xlrd.XL_CELL_BOOLEAN:
    return _cell(bool(value))
  if kind == xlrd.XL_CELL_ERROR:
    return _cell(xlrd.error_text_from_code.get(value, value))
  return _cell(value)


def _xls(data: bytes) -> str:
  """As _xlsx: one table per sheet, whole numbers as the sheet shows them (1930, not 1930.0), dates as dates."""
  xlrd = _load("xlrd")
  book = xlrd.open_workbook(file_contents=data)
  try:
    blocks: list[str] = []
    for sheet in book.sheets():
      table = _table([[_xls_value(xlrd, book, c) for c in sheet.row(r)] for r in range(sheet.nrows)])
      if table:
        blocks.append(f"## {sheet.name}\n\n{table}")
    return "\n\n".join(blocks)
  finally:
    book.release_resources()


# PowerPoint 97-2003 record types.
_PPT_DOCUMENT = 0x03E8
_PPT_SLIDE = 0x03EE
_PPT_SLIDE_LIST_WITH_TEXT = 0x0FF0
_PPT_SLIDE_PERSIST_ATOM = 0x03F3
_PPT_TEXT_CHARS_ATOM = 0x0FA0
_PPT_TEXT_BYTES_ATOM = 0x0FA8
_PPT_USER_EDIT_ATOM = 0x0FF5
_PPT_PERSIST_DIRECTORY_ATOM = 0x1772


def _ppt_records(stream: bytes, start: int, end: int) -> Iterator[tuple[int, int, int, int]]:
  """The records between start and end, one level deep: (version and instance, type, body offset, body length)."""
  at = start
  while at + 8 <= end:
    ver_inst, kind, length = struct.unpack_from("<HHI", stream, at)
    body = at + 8
    yield ver_inst, kind, body, min(length, end - body)
    at = body + length


def _ppt_atom_text(stream: bytes, kind: int, body: int, length: int) -> str:
  raw = stream[body : body + length]
  return raw.decode("utf-16-le", errors="replace") if kind == _PPT_TEXT_CHARS_ATOM else raw.decode("latin-1")


def _ppt_texts(stream: bytes, start: int, end: int) -> list[str]:
  """Every text atom inside a container, in order."""
  found: list[str] = []
  for ver_inst, kind, body, length in _ppt_records(stream, start, end):
    if kind in (_PPT_TEXT_CHARS_ATOM, _PPT_TEXT_BYTES_ATOM):
      found.append(_ppt_atom_text(stream, kind, body, length))
    elif ver_inst & 0x000F == 0x000F:
      found.extend(_ppt_texts(stream, body, body + length))
  return found


def _ppt_persist_offsets(stream: bytes, current_user: bytes) -> tuple[dict[int, int], int]:
  """The persist directory (persist id to stream offset) of the latest save, and the document's persist id: the
  Current User stream points at the last UserEditAtom, each edit at the one before."""
  edit: int = struct.unpack_from("<I", current_user, 16)[0]
  offsets: dict[int, int] = {}
  doc_ref: int | None = None
  seen: set[int] = set()
  while edit and edit not in seen and edit + 28 <= len(stream):
    seen.add(edit)
    if struct.unpack_from("<HHI", stream, edit)[1] != _PPT_USER_EDIT_ATOM:
      break
    last_edit, directory, persist_ref = struct.unpack_from("<III", stream, edit + 16)
    if doc_ref is None:
      doc_ref = persist_ref
    _, kind, length = struct.unpack_from("<HHI", stream, directory)
    if kind == _PPT_PERSIST_DIRECTORY_ATOM:
      at, end = directory + 8, directory + 8 + length
      while at + 4 <= end:
        info = struct.unpack_from("<I", stream, at)[0]
        first, count = info & 0xFFFFF, info >> 20
        for i in range(count):
          # The newer save wins: it is read first.
          offsets.setdefault(first + i, struct.unpack_from("<I", stream, at + 4 + i * 4)[0])
        at += 4 + count * 4
    edit = last_edit
  if doc_ref is None:
    raise KeyError("no saved edit")
  return offsets, doc_ref


def _ppt_slides(stream: bytes, current_user: bytes | None) -> list[list[str]]:
  """Each slide's texts in slide order: the placeholder text the slide list holds, then the slide's own text boxes."""
  if current_user is not None:
    try:
      offsets, doc_ref = _ppt_persist_offsets(stream, current_user)
      doc_at = offsets[doc_ref]
      _, kind, length = struct.unpack_from("<HHI", stream, doc_at)
      if kind == _PPT_DOCUMENT:
        slides: list[tuple[int, list[str]]] = []
        for ver_inst, kind, body, size in _ppt_records(stream, doc_at + 8, doc_at + 8 + length):
          # Instance 0 is the slides' list (1 the masters', 2 the notes').
          if kind != _PPT_SLIDE_LIST_WITH_TEXT or ver_inst >> 4 != 0:
            continue
          for _, inner, at, inner_size in _ppt_records(stream, body, body + size):
            if inner == _PPT_SLIDE_PERSIST_ATOM:
              slides.append((struct.unpack_from("<I", stream, at)[0], []))
            elif inner in (_PPT_TEXT_CHARS_ATOM, _PPT_TEXT_BYTES_ATOM) and slides:
              slides[-1][1].append(_ppt_atom_text(stream, inner, at, inner_size))
        out: list[list[str]] = []
        for ref, texts in slides:
          slide_at = offsets.get(ref)
          if slide_at is not None:
            _, kind, size = struct.unpack_from("<HHI", stream, slide_at)
            if kind == _PPT_SLIDE:
              texts = [*texts, *_ppt_texts(stream, slide_at + 8, slide_at + 8 + size)]
          out.append(texts)
        return out
    except (struct.error, KeyError):
      pass
  # No usable directory: the slides as they lie in the stream.
  return [_ppt_texts(stream, body, body + size) for _, kind, body, size in _ppt_records(stream, 0, len(stream)) if kind == _PPT_SLIDE]


def _ppt(ole: Any) -> str:
  stream: bytes = ole.openstream("PowerPoint Document").read()
  current_user: bytes | None = ole.openstream("Current User").read() if ole.exists("Current User") else None
  blocks: list[str] = []
  for number, texts in enumerate(_ppt_slides(stream, current_user), start=1):
    paragraphs = [js_trim(p) for t in texts for p in re.split(r"[\r\n\x0b]", t)]
    text = "\n".join(p for p in paragraphs if p)
    if text:
      blocks.append(f"## Slide {number}\n\n{text}")
  return "\n\n".join(blocks)


def _ole(data: bytes) -> str:
  olefile = _load("olefile")
  with olefile.OleFileIO(io.BytesIO(data)) as ole:
    if ole.exists("WordDocument"):
      return _doc(ole)
    if ole.exists("Workbook") or ole.exists("Book"):
      return _xls(data)
    if ole.exists("PowerPoint Document"):
      return _ppt(ole)
  raise ValueError("office: an OLE file that is no Word, Excel or PowerPoint document")


# Destinations whose text is not the document's: tables of fonts, colours and styles, metadata, pictures, embedded
# objects, field instructions and the like ({\*\dest ...} groups are skipped as well, whatever they are).
_RTF_SKIPPED = frozenset(
  {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "objdata", "themedata", "colorschememapping",
    "latentstyles", "datastore", "listtable", "listoverridetable", "rsidtbl", "revtbl", "generator", "xmlnstbl",
    "filetbl", "fldinst", "header", "headerl", "headerr", "headerf", "footer", "footerl", "footerr", "footerf",
    "footnote", "annotation", "atnid", "atnauthor", "pgdsctbl", "xe", "tc", "nonshppict", "userprops",
  }
)  # fmt: skip
# Control words that are text: paragraph and break ends, cells and rows in Word's stream form, typographic marks.
_RTF_SYMBOLS = {
  "par": "\r", "sect": "\r", "page": "\r", "line": "\x0b", "tab": "\t", "cell": "\x07", "nestcell": "\x07",
  "row": "\x07", "nestrow": "\x07", "emdash": "\u2014", "endash": "\u2013", "bullet": "\u2022", "lquote": "\u2018",
  "rquote": "\u2019", "ldblquote": "\u201c", "rdblquote": "\u201d", "emspace": " ", "enspace": " ", "qmspace": " ",
}  # fmt: skip
_RTF_TOKEN = re.compile(rb"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|[\r\n]+|([^\\{}\r\n]+)", re.S)


def _rtf_codec(number: int | None) -> str:
  name = f"cp{number}" if number else "cp1252"
  try:
    codecs.lookup(name)
  except LookupError:
    return "cp1252"
  return name


def _rtf_text(data: bytes) -> str:
  """The text of an RTF file in Word's stream form (\\r paragraphs, \\x07 cells and rows), for _word_text_to_markdown."""
  out: list[str] = []
  pending = bytearray()  # \'hh bytes, decoded together (a double-byte code page spends two on a letter)
  codec = "cp1252"
  stack: list[tuple[bool, int]] = []
  skip = False
  uc = 1  # fallback characters that follow a \uN
  to_skip = 0
  group_start = False

  def flush() -> None:
    if pending:
      out.append(pending.decode(codec, errors="replace"))
      pending.clear()

  def emit(text: str) -> None:
    flush()
    if not skip:
      out.append(text)

  at = 0
  while at < len(data):
    m = _RTF_TOKEN.match(data, at)
    if m is None:
      at += 1
      continue
    at = m.end()
    word, arg, hex_byte, symbol, brace, plain = m.group(1, 2, 3, 4, 5, 6)
    opened, group_start = group_start, False
    if brace == b"{":
      flush()
      stack.append((skip, uc))
      group_start = True
    elif brace == b"}":
      flush()
      if stack:
        skip, uc = stack.pop()
      to_skip = 0
    elif hex_byte is not None:
      if to_skip:
        to_skip -= 1
      elif not skip:
        pending.append(int(hex_byte, 16))
    elif word is not None:
      name = word.decode("ascii")
      number = int(arg) if arg is not None else None
      if name == "bin":
        # Binary data follows the control word directly (after its one space): skip it whole.
        flush()
        at = m.start() + 4 + len(arg or b"")
        at += (1 if data[at : at + 1] == b" " else 0) + max(0, number or 0)
      elif name in _RTF_SKIPPED:
        flush()
        skip = True
      elif name == "ansicpg":
        codec = _rtf_codec(number)
      elif name == "uc" and number is not None:
        uc = number
      elif name == "u" and number is not None:
        emit(chr(number + 0x10000 if number < 0 else number))
        to_skip = uc
      elif name in _RTF_SYMBOLS:
        emit(_RTF_SYMBOLS[name])
    elif symbol is not None:
      if symbol == b"*":
        if opened:
          flush()
          skip = True
      elif to_skip:
        to_skip -= 1
      elif symbol in (b"\\", b"{", b"}"):
        emit(symbol.decode("ascii"))
      elif symbol == b"~":
        emit("\u00a0")
      elif symbol == b"_":
        emit("-")
      elif symbol in (b"\n", b"\r"):
        emit("\r")
    elif plain is not None:
      text = plain.decode(codec, errors="replace")
      if to_skip:
        dropped = min(to_skip, len(text))
        text, to_skip = text[dropped:], to_skip - dropped
      if text:
        emit(text)
  flush()
  return "".join(out)


# ── PDF and EPUB on the office lane ─────────────────────────────────────────────────────────────────────────────
#
# Accounted routed by the declared type or the extension (upload-types.ts declaredDocumentType), never by content, so
# a PDF named .doc or an EPUB sent with an office type reached office.ts, and AnyDoc read it from its bytes. A PDF's
# text layer is read by the PDF reader (read/pdf.py) and joined into one page, as AnyDoc gave one; a page under the
# scan threshold rejects the whole document with AnyDoc's needsOcr message, as AnyDoc did without an `ocr` option
# (DECISIONS, documents gate).


class NeedsOcrError(ValueError):
  """AnyDoc's `needsOcr` rejection, with `code` and the 1-based `pages`."""

  code = "needsOcr"

  def __init__(self, pages: list[int], page_count: int) -> None:
    self.pages = pages
    super().__init__(needs_ocr_message(pages, page_count))


def needs_ocr_message(pages: list[int], page_count: int) -> str:
  """AnyDoc 0.2.4's wording: 'page 2 of 2 needs OCR', 'pages 1-2, 4-6 of 7 need OCR', 'all 2 pages need OCR'."""
  if len(pages) == page_count and page_count > 1:
    return f"all {page_count} pages need OCR"
  if len(pages) == 1:
    return f"page {pages[0]} of {page_count} needs OCR"
  runs: list[str] = []
  start = prev = pages[0]
  for page in pages[1:]:
    if page == prev + 1:
      prev = page
      continue
    runs.append(str(start) if start == prev else f"{start}-{prev}")
    start = prev = page
  runs.append(str(start) if start == prev else f"{start}-{prev}")
  return f"pages {', '.join(runs)} of {page_count} need OCR"


def _pdf(data: bytes) -> str:
  from api.documents.read import pdf

  result = pdf._read_text_layer(data)
  if result.pages_needing_vision:
    raise NeedsOcrError(result.pages_needing_vision, result.page_count)
  return "\n\n".join(page.text for page in result.pages)


_OPF_NS = "{http://www.idpf.org/2007/opf}"
_CONTAINER_NS = "{urn:oasis:names:tc:opendocument:xmlns:container}"


def _epub(archive: zipfile.ZipFile) -> str:
  """The spine's documents in reading order, each reduced to its text (read/text.py html_to_text)."""
  from api.documents.read.text import html_to_text

  container = ElementTree.fromstring(archive.read("META-INF/container.xml"))
  rootfile = container.find(f".//{_CONTAINER_NS}rootfile")
  opf_path = rootfile.get("full-path") if rootfile is not None else None
  if not opf_path:
    raise ValueError("epub: no package document")
  package = ElementTree.fromstring(archive.read(opf_path))
  base = posixpath.dirname(opf_path)
  manifest = {item.get("id"): item.get("href") for item in package.iter(f"{_OPF_NS}item")}
  parts: list[str] = []
  for itemref in package.iter(f"{_OPF_NS}itemref"):
    href = manifest.get(itemref.get("idref"))
    if not href:
      continue
    text = html_to_text(archive.read(posixpath.normpath(posixpath.join(base, href))).decode("utf-8", errors="replace"))
    if text:
      parts.append(text)
  return "\n\n".join(parts)


# The delimiters a CSV is told by, in the order AnyDoc prefers them when two fit the rows as well.
_CSV_DELIMITERS = (",", ";", "\t", "|")


def _csv_rows(text: str, delimiter: str) -> list[list[str]]:
  """RFC 4180 records: a quoted field may hold the delimiter, line breaks and doubled quotes."""
  rows: list[list[str]] = []
  row: list[str] = []
  field: list[str] = []
  quoted = False
  i = 0
  while i < len(text):
    ch = text[i]
    if quoted:
      if ch == '"':
        if text[i + 1 : i + 2] == '"':
          field.append('"')
          i += 1
        else:
          quoted = False
      else:
        field.append(ch)
    elif ch == '"':
      quoted = True
    elif ch == delimiter:
      row.append("".join(field))
      field = []
    elif ch in "\r\n":
      if ch == "\r" and text[i + 1 : i + 2] == "\n":
        i += 1
      row.append("".join(field))
      rows.append(row)
      row, field = [], []
    else:
      field.append(ch)
    i += 1
  if field or row:
    row.append("".join(field))
    rows.append(row)
  return rows


def _csv(data: bytes) -> str:
  """A CSV as one pipe table. UTF-8 (a BOM dropped), else Windows-1252 as Swedish bank and accounting exports write
  it. The delimiter is the one of , ; tab and | that splits the most rows into the same number of fields (more than
  one), then into the most fields, then the first in that order: a semicolon export with decimal-comma amounts holds
  more commas than semicolons, and only the semicolon splits every row alike."""
  try:
    text = data.decode("utf-8-sig")
  except UnicodeDecodeError:
    text = data.decode("cp1252", errors="ignore")
  parsed = {d: [r for r in _csv_rows(text, d) if r != [""]] for d in _CSV_DELIMITERS}
  delimiter = max(_CSV_DELIMITERS, key=lambda d: _csv_fit(parsed[d]))
  return _table([[_cell(c) for c in row] for row in parsed[delimiter]])


def _csv_fit(rows: list[list[str]]) -> tuple[int, int]:
  """(rows sharing the most common field count, that count), the larger count when two are as common; (0, 0) when
  the delimiter splits no row."""
  tally: dict[int, int] = {}
  for row in rows:
    if len(row) > 1:
      tally[len(row)] = tally.get(len(row), 0) + 1
  if not tally:
    return (0, 0)
  return max((n, width) for width, n in tally.items())


def _to_markdown(data: bytes) -> str:
  if data.startswith(_OLE_MAGIC):
    return _ole(data)
  # AnyDoc tells RTF at byte 0 only: whitespace-led content is unrecognized.
  if data.startswith(b"{\\rtf"):
    return _word_text_to_markdown(_rtf_text(data))
  if data.startswith(b"%PDF"):
    return _pdf(data)
  if data.startswith(b"PK"):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      names = set(archive.namelist())
      if "mimetype" in names and archive.read("mimetype").startswith(b"application/epub+zip"):
        return _epub(archive)
      if "word/document.xml" in names:
        return _docx(data)
      if "xl/workbook.xml" in names:
        return _xlsx(data)
      if "ppt/presentation.xml" in names:
        return _pptx(archive)
      if "mimetype" in names and archive.read("mimetype").startswith(b"application/vnd.oasis.opendocument"):
        return _odf(data)
    raise ValueError("office: unknown archive format")
  raise ValueError(UNRECOGNIZED_CONTENT)


async def read_office_document(data: bytes, mime_type: str | None = None) -> list[ReadPage]:
  """AnyDoc detects a format from its signature, and CSV has none: unnamed, every CSV was refused as "unrecognized file
  content" five times and then left unread (414 files, seen 2026-09-24..10-28). A text/csv document is named CSV."""
  # The libraries load lazily, as AnyDoc did, so a missing one is about the environment, not the document.
  for name in ("docx", "openpyxl", "odf.opendocument", "xlrd", "olefile"):
    _load(name)
  convert = _csv if mime_type == "text/csv" else _to_markdown
  md = js_trim(await anyio.to_thread.run_sync(convert, data))
  if not md:
    return []
  return [ReadPage(page_no=1, text=md, reader="office", has_text_layer=True)]
