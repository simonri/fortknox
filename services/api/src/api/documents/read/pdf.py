"""PDFs (port of src/lib/documents/read/pdf.ts): the text layer is read page by page, with the position of every text
run. A page with no text layer is a scan: it is handed to the model as a single-page PDF (Claude reads a PDF natively;
no rasterizer).

unpdf (pdf.js) becomes pypdfium2 (npm_deps.csv), and pdf-lib's page copy becomes pypdfium2's import_pages (one PDF
library rather than two; DECISIONS, documents.api.03). PDFium reports a text run as a rectangle per printed line
segment where pdf.js reported its text items, so the boxes cover the same runs and differ in the last decimal (PDFium's
box is the glyphs' extent, pdf.js's the font size above the baseline). Loaded lazily, as the TS loaded unpdf, so a
deployment without the binding reads every other kind and leaves PDFs unread (ReaderUnavailableError).

PDFium is not thread-safe: every call into it runs in a worker thread under one process-wide lock.
"""

import importlib
import re
import threading
from dataclasses import dataclass, field
from typing import Any

import anyio

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.read.types import ReaderUnavailableError, ReadPage, WordBox
from api.money import js_math_round


@dataclass(frozen=True, slots=True)
class PdfReadResult:
  pages: list[ReadPage]
  # 1-based pages that need the model.
  pages_needing_vision: list[int]
  page_count: int
  # 1-based pages kept from their text layer that also paint an image and carry little text: a table or a figure
  # pasted in as a picture. The model reads them whole when it may; the text layer stands until then.
  pages_with_images: list[int] = field(default_factory=list)


# Below this many non-space characters a page counts as a scan. A scanner's stamp or a lone page number is not a text
# layer worth keeping instead of the page itself. Measured on the trial set: every page the rule sends to the model is a
# full-page image, and no text page falls under it.
SCANNED_PAGE_MAX_CHARS = 16

# A page that paints an image and has fewer text characters than this is read by the model too: its text layer is
# only a heading or a stamp around the picture (prod 2026-09-24: a shareholders' agreement's cap table was an image
# under "Schedule 1.2 - Cap Table" and a signing stamp, 166 characters, so the table itself never reached an agent).
# A page of running text with a logo or a signature seal is well above it.
IMAGE_PAGE_MAX_CHARS = 400

_import_module = importlib.import_module
_pdfium: Any = None
_lock = threading.Lock()


def _load_pdfium() -> Any:
  """The reader, loaded once; a failed load is not kept, so the next call tries again."""
  global _pdfium
  if _pdfium is None:
    try:
      _pdfium = _import_module("pypdfium2")
    except Exception as err:
      raise ReaderUnavailableError("pdf_text", err) from err
  return _pdfium


def _round(n: float) -> float:
  return js_math_round(n * 10) / 10


# JS `\s`: WhiteSpace and LineTerminator.
_JS_SPACE_RE = js_re(r"\s")
_RUN_SPACES_RE = re.compile("[ \t]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def page_text(raw: str) -> str:
  """The page as lines: PDFium ends a printed line with CRLF, as pdf.js marked it with hasEOL."""
  lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
  out = "\n".join(js_trim(_RUN_SPACES_RE.sub(" ", line)) for line in lines)
  return js_trim(_BLANK_LINES_RE.sub("\n\n", out))


def _read_text_layer(data: bytes) -> PdfReadResult:
  pdfium = _load_pdfium()
  image_type = pdfium.raw.FPDF_PAGEOBJ_IMAGE
  with _lock:
    doc = pdfium.PdfDocument(data)
    try:
      pages: list[ReadPage] = []
      needing_vision: list[int] = []
      with_images: list[int] = []
      count = len(doc)
      for index in range(count):
        page_no = index + 1
        page = doc[index]
        textpage = page.get_textpage()
        try:
          text = page_text(textpage.get_text_range())
          chars = _utf16_len(_JS_SPACE_RE.sub("", text))
          if chars < SCANNED_PAGE_MAX_CHARS:
            needing_vision.append(page_no)
            continue
          if chars < IMAGE_PAGE_MAX_CHARS and any(True for _ in page.get_objects(filter=(image_type,))):
            with_images.append(page_no)
          width, height = page.get_size()
          words: list[WordBox] = []
          for i in range(textpage.count_rects()):
            left, bottom, right, top = textpage.get_rect(i)
            run = textpage.get_text_bounded(left, bottom, right, top)
            if not js_trim(run):
              continue
            # PDF space has its origin at the bottom; store a top-left origin.
            words.append(WordBox(t=run, x0=_round(left), y0=_round(height - top), x1=_round(right), y1=_round(height - bottom)))
          pages.append(
            ReadPage(
              page_no=page_no,
              text=text,
              reader="pdf_text",
              has_text_layer=True,
              words=words or None,
              page_width=_round(width),
              page_height=_round(height),
            )
          )
        finally:
          textpage.close()
          page.close()
      return PdfReadResult(pages=pages, pages_needing_vision=needing_vision, pages_with_images=with_images, page_count=count)
    finally:
      doc.close()


async def read_pdf_text_layer(data: bytes) -> PdfReadResult:
  _load_pdfium()
  return await anyio.to_thread.run_sync(_read_text_layer, data)


def _single_page(data: bytes, page_no: int) -> bytes:
  import io

  pdfium = _load_pdfium()
  with _lock:
    src = pdfium.PdfDocument(data)
    out = pdfium.PdfDocument.new()
    try:
      out.import_pages(src, [page_no - 1])
      buffer = io.BytesIO()
      out.save(buffer)
      return buffer.getvalue()
    finally:
      out.close()
      src.close()


async def extract_single_page_pdf(data: bytes, page_no: int) -> bytes:
  """A single page as its own PDF, for the model."""
  return await anyio.to_thread.run_sync(_single_page, data, page_no)
