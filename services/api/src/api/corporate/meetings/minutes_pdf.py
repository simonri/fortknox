"""The minutes (protokoll) of a meeting as a PDF (port of src/lib/bolaget/meetings/minutes-pdf.tsx). Content comes from
minutes_pdf_data.py; the template only lays it out. Swedish only."""

import io
from pathlib import Path

import anyio
import pypdfium2

from api.common.pdf.render import render_html, render_pdf
from api.corporate.meetings.minutes_pdf_data import MinutesPdfData
from api.documents.read.pdf import _lock as pdfium_lock

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATE = "corporate/minutes.html"


def render_minutes_html(data: MinutesPdfData) -> str:
  return render_html(_TEMPLATE, {"data": data, "document_title": None}, [_TEMPLATES_DIR])


async def render_minutes_pdf(data: MinutesPdfData, *, document_title: str | None = None) -> bytes:
  """`document_title`: the file's own title, by default the one the minutes print."""
  return await render_pdf(_TEMPLATE, {"data": data, "document_title": document_title}, [_TEMPLATES_DIR])


def _appended(pdf: bytes, appendix: bytes) -> bytes:
  # PDFium is not thread-safe: the document readers share the lock.
  with pdfium_lock:
    out, source = pypdfium2.PdfDocument(pdf), pypdfium2.PdfDocument(appendix)
    try:
      out.import_pages(source)
      buffer = io.BytesIO()
      out.save(buffer)
      return buffer.getvalue()
    finally:
      source.close()
      out.close()


async def append_pdf(pdf: bytes, appendix: bytes) -> bytes:
  """The pages of `appendix` after those of `pdf`, which keeps its title."""
  return await anyio.to_thread.run_sync(_appended, pdf, appendix)
