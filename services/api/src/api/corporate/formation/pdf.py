"""A formation document as a printable A4 PDF (port of src/lib/formation/pdf.tsx). The template only lays the model out."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, cast

from api.common.js_regex import js_re
from api.common.pdf.render import render_html, render_pdf
from api.corporate.formation.document_model import FormationDocument

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATE: Final = "corporate/formation.html"
_SPECIAL_SPACES = js_re(r"[\u2009\u202f\u00a0]")


def pdf_text(value: str) -> str:
  """Accounted's PDF font was WinAnsi only: arrows, the true minus and narrow spaces become plain characters."""
  return _SPECIAL_SPACES.sub(" ", value.replace("\u2192", "->").replace("\u2212", "-"))


def _printable(value: Any) -> Any:
  if isinstance(value, str):
    return pdf_text(value)
  if isinstance(value, Mapping):
    return {key: _printable(item) for key, item in value.items()}
  return [_printable(item) for item in value] if isinstance(value, list) else value


def _context(doc: FormationDocument) -> dict[str, Any]:
  return {"doc": cast(FormationDocument, _printable(doc))}


def render_formation_html(doc: FormationDocument) -> str:
  return render_html(_TEMPLATE, _context(doc), [_TEMPLATES_DIR])


async def render_formation_pdf(doc: FormationDocument) -> bytes:
  return await render_pdf(_TEMPLATE, _context(doc), [_TEMPLATES_DIR])
