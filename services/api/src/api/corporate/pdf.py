"""The aktiebok printout (ABL 5:10, 7:28), a holder's extract and an aktiebrev (ABL 6:2) as PDFs (port of src/lib/bolaget/pdf.tsx). Swedish
only, like every statutory document. Content comes from pdf_data.py; the templates only lay it out."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from api.common.pdf.render import render_html, render_pdf
from api.corporate.pdf_data import AktiebokPdfData, AktiebrevData, HolderExtractData, company_line, format_count, format_pct, range_label

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_AKTIEBOK: Final = "corporate/aktiebok.html"
_HOLDER_EXTRACT: Final = "corporate/holder_extract.html"
_AKTIEBREV: Final = "corporate/aktiebrev.html"


def _context(data: AktiebokPdfData | HolderExtractData | AktiebrevData) -> Mapping[str, Any]:
  return {"data": data, "company_line": company_line(data["company"]), "count": format_count, "pct": format_pct, "range_label": range_label}


def render_aktiebok_html(data: AktiebokPdfData) -> str:
  return render_html(_AKTIEBOK, _context(data), [_TEMPLATES_DIR])


async def render_aktiebok_pdf(data: AktiebokPdfData) -> bytes:
  return await render_pdf(_AKTIEBOK, _context(data), [_TEMPLATES_DIR])


def render_holder_extract_html(data: HolderExtractData) -> str:
  return render_html(_HOLDER_EXTRACT, _context(data), [_TEMPLATES_DIR])


async def render_holder_extract_pdf(data: HolderExtractData) -> bytes:
  return await render_pdf(_HOLDER_EXTRACT, _context(data), [_TEMPLATES_DIR])


def render_aktiebrev_html(data: AktiebrevData) -> str:
  return render_html(_AKTIEBREV, _context(data), [_TEMPLATES_DIR])


async def render_aktiebrev_pdf(data: AktiebrevData) -> bytes:
  return await render_pdf(_AKTIEBREV, _context(data), [_TEMPLATES_DIR])
