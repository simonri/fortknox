"""The minutes (protokoll) of a meeting as a PDF (port of src/lib/bolaget/meetings/minutes-pdf.tsx). Content comes from
minutes_pdf_data.py; the template only lays it out. Swedish only."""

from pathlib import Path

from api.common.pdf.render import render_html, render_pdf
from api.corporate.meetings.minutes_pdf_data import MinutesPdfData

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATE = "corporate/minutes.html"


def render_minutes_html(data: MinutesPdfData) -> str:
  return render_html(_TEMPLATE, {"data": data}, [_TEMPLATES_DIR])


async def render_minutes_pdf(data: MinutesPdfData) -> bytes:
  return await render_pdf(_TEMPLATE, {"data": data}, [_TEMPLATES_DIR])
