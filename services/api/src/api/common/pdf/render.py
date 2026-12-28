"""The PDF rendering base (PLAN 4.6): every react-pdf document of Accounted becomes a Jinja2 HTML template that
WeasyPrint renders.

A module keeps its templates in its own package (`api/<module>/templates/`) and calls `render_pdf` with that
directory; they extend `pdf/base.html` from here, which loads Accounted's invoice fonts (public/fonts/invoice:
Source Sans 3 and Source Serif 4, SIL OFL, bundled under `fonts/`) and sets the A4 page. Autoescaping is on: values
reach the template as data, never as markup. Rendering is CPU-bound, so the async entry point runs it in a thread.
"""

from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import Any

import anyio
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape

PDF_DIR = Path(__file__).parent
FONTS_DIR = PDF_DIR / "fonts"
TEMPLATES_DIR = PDF_DIR / "templates"

# The invoice font families (Accounted's invoice fonts setting): the CSS family names the templates use.
FONT_FAMILIES = {"sans": "Source Sans 3", "serif": "Source Serif 4"}


@cache
def _environment(template_dirs: tuple[Path, ...]) -> Environment:
  env = Environment(
    loader=ChoiceLoader([FileSystemLoader(str(d)) for d in (*template_dirs, TEMPLATES_DIR)]),
    autoescape=select_autoescape(default=True, default_for_string=True),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
  )
  env.globals["fonts_url"] = FONTS_DIR.as_uri()
  env.globals["font_families"] = FONT_FAMILIES
  return env


def render_html(template_name: str, context: Mapping[str, Any], template_dirs: Iterable[Path] = ()) -> str:
  """The HTML a template renders to (useful in tests and for an HTML preview of the same document)."""
  return _environment(tuple(Path(d) for d in template_dirs)).get_template(template_name).render(**context)


def lay_out_html(html: str, *, base_url: str | None = None) -> Any:
  """The HTML laid out on pages: a weasyprint Document, for a caller that reads where things landed (page.anchors)
  before it writes the PDF. `base_url` resolves relative URLs (images, stylesheets) in the HTML."""
  from weasyprint import HTML  # heavy import (pango, fonttools): only paid by processes that render

  return HTML(string=html, base_url=base_url or PDF_DIR.as_uri() + "/").render()


def html_to_pdf(html: str, *, base_url: str | None = None) -> bytes:
  """Render an HTML string to PDF bytes."""
  return lay_out_html(html, base_url=base_url).write_pdf()


def render_pdf_sync(template_name: str, context: Mapping[str, Any], template_dirs: Iterable[Path] = ()) -> bytes:
  return html_to_pdf(render_html(template_name, context, template_dirs))


async def render_pdf(template_name: str, context: Mapping[str, Any], template_dirs: Iterable[Path] = ()) -> bytes:
  """Render `template_name` with `context` to PDF bytes, off the event loop."""
  dirs = tuple(Path(d) for d in template_dirs)
  return await anyio.to_thread.run_sync(lambda: render_pdf_sync(template_name, context, dirs))
