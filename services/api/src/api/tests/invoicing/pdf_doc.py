"""Reading the ported invoice PDF the way Accounted's template tests read react-pdf's (the port of their helpers:
src/lib/invoices/__tests__/pdf-tree.ts, the `layOut` seam over @react-pdf/layout and tests/pdf-text.ts).

The TS tests read three things, each with a counterpart here:

- The element tree InvoicePDF() returns (`treeText`, `treeTextLeaves`): the decisions the template makes. Here that is
  `invoice_pdf_view` (the same decisions on plain data) and the HTML it renders, read as text leaves in document order
  (`text_leaves`, `tree_text`). The page numbers react-pdf drew from a `render` callback are CSS counters here, so they
  are read from the PDF (`pdf_page_texts`).
- The laid-out pages (`layOut`): WeasyPrint's layout of the same HTML (`lay_out`). Its boxes carry absolute page
  coordinates in CSS px; `placed_texts` turns every block that holds lines of text (react-pdf's TEXT node) into page,
  top, bottom, left, right and its lines, in points.
- The PDF bytes (`renderToBuffer`, pdfTextStrings): `render_invoice_pdf_document`, read with pypdfium2.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from html.parser import HTMLParser
from typing import Any

import pypdfium2
from api.common.pdf.render import PDF_DIR
from api.invoices.pdf_template import InvoicePdfProps, invoice_pdf_view, render_invoice_pdf_document, render_invoice_pdf_html

PX_TO_PT = 0.75


def pdf_props(
  invoice: Mapping[str, Any],
  customer: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  company: Mapping[str, Any],
  **kwargs: Any,
) -> InvoicePdfProps:
  return InvoicePdfProps(invoice=invoice, customer=customer, items=items, company=company, **kwargs)


def view(props: InvoicePdfProps) -> dict[str, Any]:
  return invoice_pdf_view(props)


def html(props: InvoicePdfProps) -> str:
  return render_invoice_pdf_html(props)


def _is_word_markup(tag: str, attrs: Mapping[str, str | None]) -> bool:
  """The markup pdf_template puts inside a word (an unbreakable `span.w` part, a <wbr> between parts): react-pdf's
  string was one leaf, so it is read through."""
  return tag == "wbr" or (tag == "span" and (attrs.get("class") or "").split() == ["w"])


class _Leaves(HTMLParser):
  def __init__(self) -> None:
    super().__init__(convert_charrefs=True)
    self.leaves: list[str] = []
    self._skip = 0
    # Whether the last leaf is still open: only word markup has come since its text.
    self._open = False
    self._spans: list[bool] = []

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    if tag in ("style", "script", "head", "title"):
      self._skip += 1
    word = _is_word_markup(tag, dict(attrs))
    if tag == "span":
      self._spans.append(word)
    if not word:
      self._open = False

  def handle_endtag(self, tag: str) -> None:
    if tag in ("style", "script", "head", "title"):
      self._skip -= 1
    word = self._spans.pop() if tag == "span" and self._spans else False
    if not word:
      self._open = False

  def handle_data(self, data: str) -> None:
    if self._skip:
      return
    if self._open and self.leaves:
      self.leaves[-1] += data
    elif data.strip():
      self.leaves.append(data)
      self._open = True


def text_leaves(source: InvoicePdfProps | str) -> list[str]:
  """Every text leaf of the rendered HTML in document order (pdf-tree.ts treeTextLeaves)."""
  parser = _Leaves()
  parser.feed(source if isinstance(source, str) else html(source))
  return parser.leaves


def tree_text(source: InvoicePdfProps | str) -> str:
  """The document's text, a line per leaf (pdf-tree.ts treeText)."""
  return "\n".join(text_leaves(source))


def dom(source: InvoicePdfProps | str) -> Any:
  """The rendered HTML parsed as WeasyPrint parses it (an ElementTree root; SVG tags carry the SVG namespace)."""
  from weasyprint import HTML

  return HTML(string=source if isinstance(source, str) else html(source)).etree_element


def local_name(element: Any) -> str:
  return element.tag.rsplit("}", 1)[-1]


def by_class(root: Any, name: str) -> list[Any]:
  return [el for el in root.iter() if name in (el.get("class") or "").split()]


def own_text(element: Any) -> str | None:
  """The text of an element that holds nothing but text and word markup (react-pdf's TEXT leaf), else None."""
  if any(not _is_word_markup(local_name(child), child.attrib) for child in element.iter() if child is not element):
    return None
  return "".join(element.itertext())


def element_leaves(element: Any) -> list[str]:
  """The element's text leaves in document order (pdf-tree.ts treeTextLeaves on a subtree)."""
  out: list[str] = []
  open_leaf = False

  def data(text: str | None) -> None:
    nonlocal open_leaf
    if not text:
      return
    if open_leaf and out:
      out[-1] += text
    elif text.strip():
      out.append(text)
      open_leaf = True

  def visit(el: Any) -> None:
    nonlocal open_leaf
    word = _is_word_markup(local_name(el), el.attrib)
    if not word:
      open_leaf = False
    data(el.text)
    for child in el:
      visit(child)
      data(child.tail)
    if not word:
      open_leaf = False

  visit(element)
  return out


def render(props: InvoicePdfProps) -> bytes:
  return render_invoice_pdf_document(props)


_WS = re.compile(r"\s+")


def squeeze_ws(text: str) -> str:
  """Runs of whitespace (no-break spaces and the extractor's line breaks included) as one space."""
  return _WS.sub(" ", text.replace(" ", " ").replace("￾", "").replace("\x02", "")).strip()


def pdf_page_texts(pdf: bytes) -> list[str]:
  """Each page's text in page order, whitespace squeezed (tests/pdf-text.ts pdfTextStrings for WeasyPrint's PDF)."""
  doc = pypdfium2.PdfDocument(pdf)
  try:
    return [squeeze_ws(doc[i].get_textpage().get_text_range()) for i in range(len(doc))]
  finally:
    doc.close()


def page_count(pdf: bytes) -> int:
  doc = pypdfium2.PdfDocument(pdf)
  try:
    return len(doc)
  finally:
    doc.close()


# ── Layout ───────────────────────────────────────────────────────────────────────────────────────────────────────


@cache
def _font_config() -> Any:
  """One font map for every layout: pango starts a thread for each, and it lives until a full garbage collection."""
  from weasyprint.text.fonts import FontConfiguration

  return FontConfiguration()


def lay_out(source: InvoicePdfProps | str) -> list[Any]:
  """WeasyPrint's laid-out pages of the template (`layOut`): one PageBox per page."""
  from weasyprint import HTML

  document = HTML(string=source if isinstance(source, str) else html(source), base_url=PDF_DIR.as_uri() + "/").render(font_config=_font_config())
  return [page._page_box for page in document.pages]


def walk(box: Any) -> Iterator[Any]:
  yield box
  for child in getattr(box, "children", ()):
    yield from walk(child)


def classes(box: Any) -> set[str]:
  element = getattr(box, "element", None)
  if element is None or not hasattr(element, "get"):
    return set()
  return set((element.get("class") or "").split())


def page_height_pt(page: Any) -> float:
  return page.margin_height() * PX_TO_PT


def page_width_pt(page: Any) -> float:
  return page.margin_width() * PX_TO_PT


@dataclass
class Line:
  text: str
  # The ink: from the block's content edge to the right edge of the last glyph run, in points.
  ink: float
  height: float


@dataclass
class Placed:
  """A block that holds lines of text (react-pdf's TEXT node), in page coordinates and points."""

  page: int
  box: Any
  text: str
  top: float
  bottom: float
  left: float
  # The box's right edge (react-pdf's left + box.width), and the furthest the ink reaches (box or glyphs).
  right: float
  width: float
  ink_right: float
  # The widest line's glyph runs alone, whatever the alignment (react-pdf's xAdvance).
  glyphs: float
  lines: list[Line] = field(default_factory=list)


def _text_boxes(box: Any) -> Iterator[Any]:
  """The glyph runs under `box`; a <wbr> break opportunity is a zero-width run of its own and prints nothing."""
  for node in walk(box):
    if type(node).__name__ == "TextBox" and node.text != "\u200b":
      yield node


def _placed(index: int, block: Any) -> Placed:
  content_x = block.content_box_x()
  lines: list[Line] = []
  glyphs = 0.0
  for line in block.children:
    if type(line).__name__ != "LineBox":
      continue
    runs = list(_text_boxes(line))
    text = "".join(run.text for run in runs)
    glyphs = max(glyphs, sum(run.width for run in runs) * PX_TO_PT)
    right = max((run.position_x + run.width for run in runs), default=content_x)
    lines.append(Line(text=text, ink=(right - content_x) * PX_TO_PT, height=line.height * PX_TO_PT))
  top = block.position_y * PX_TO_PT
  left = block.position_x * PX_TO_PT
  height = block.margin_height() * PX_TO_PT
  width = block.width * PX_TO_PT
  ink_right = max((line.ink for line in lines), default=0.0) + content_x * PX_TO_PT
  return Placed(
    page=index,
    box=block,
    text="".join(line.text for line in lines),
    top=top,
    bottom=top + height,
    left=left,
    right=left + block.border_width() * PX_TO_PT,
    ink_right=max(left + block.border_width() * PX_TO_PT, ink_right),
    width=width,
    glyphs=glyphs,
    lines=lines,
  )


def placed_texts(pages: Sequence[Any]) -> list[Placed]:
  """Every block whose children are line boxes, with its page index, in document order."""
  out: list[Placed] = []
  for index, page in enumerate(pages):
    for node in walk(page):
      children = getattr(node, "children", None)
      if not children or type(node).__name__ in ("LineBox", "InlineBox", "TextBox"):
        continue
      if any(type(child).__name__ == "LineBox" for child in children):
        out.append(_placed(index, node))
  return out


def squeeze(text: str) -> str:
  """The text without any whitespace: how a laid-out block is matched to the string it prints, whatever the lines."""
  return re.sub(r"\s+", "", text)


def page_text(page: Any) -> str:
  return "".join(node.text for node in _text_boxes(page))


def expect_nothing_past_the_page_edge(pages: Sequence[Any]) -> None:
  for page in pages:
    height = page_height_pt(page)
    for placed in placed_texts([page]):
      assert placed.bottom <= height + 0.5, f"{placed.text[:40]!r} ends past the page edge"


def expect_every_line_inside_its_box(pages: Sequence[Any], needle: str) -> None:
  seen = 0
  for placed in placed_texts(pages):
    if squeeze(needle) not in squeeze(placed.text):
      continue
    seen += 1
    for line in placed.lines:
      assert line.ink <= placed.width + 0.5, f"line {line.text!r} overflows its column"
  assert seen > 0
