"""How the document prints, sheet by sheet (src/lib/bokslut/ixbrl/document/print-model.ts).

Bolagsverket turns the filed document into the PDF it stores and shows. Its converter lays the XHTML out on A4 sheets and knows
nothing of the page headers, which are ordinary elements at the top of every .ar-page: a page taller than a sheet runs on to a sheet
without a header, and every header after it counts one sheet too few. A section that grows with the company (the notes) is therefore
divided into pages that each fit a sheet, by measuring its markup the way the converter lays it out.

What cannot be divided is a single piece taller than a sheet (a tagged text is one fact). It keeps a page of its own, still runs on
to sheets without a header, and its page counts the sheets it is likely to fill: an estimate, since how the converter fills the
sheets of one long piece is not exact.

The measures are the converter's own, read off the PDFs Bolagsverket's testbänk made of this document on 2026-11-24 (wkhtmltopdf
0.12.6 on A4 with 10 mm margins and the print style sheet): the body's 1em is 12 pt, a table row 16.5 pt, a paragraph line 16.2 pt,
and a line is 478 pt wide. Every height below follows from the CSS in layout.py; where a text wraps follows from the widths of its
letters. They are lengths, not money, so they are floats as in the TS."""

import math
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple


class PrintBox(NamedTuple):
  """A printed box: its height and the margins that collapse with its neighbours', in points."""

  top: float
  height: float
  bottom: float


class PrintBlock(NamedTuple):
  """A piece of a page that is never divided between two sheets."""

  html: str
  boxes: list[PrintBox]


class PrintPage(NamedTuple):
  """One .ar-page and the number of sheets it prints on (1 unless a single block is taller than a sheet)."""

  html: str
  sheets: int = 1


# The body's 16 px prints as 12 pt.
_EM = 12
# One CSS pixel, the width of every border in the style sheet.
_PX = 0.75
# `line-height: normal` of Times New Roman, as a share of the font size.
_NORMAL_LINE = 1.149
# A4 is 842 pt high; the converter leaves 10 mm (28.35 pt) at the top and the bottom.
SHEET_HEIGHT = 842 - 2 * 28.35
# `.ar-page { padding: 2em 2.5em }` above the header; in print there is none under the last element.
_PAGE_PADDING = 2 * _EM
# Kept free at the foot of every sheet a page is filled to: about one row. The row and line heights are the converter's to within a
# point per sheet; what is estimated is where a long text wraps, and that is counted on the careful side already. (The margin under
# a page's last element needs no room: the converter drops it at the foot of a sheet.)
_SPARE = 16

# Font sizes of the style sheet, as a share of the body's.
_HEADER_FONT = 0.8
_CELL_FONT = 0.95

# The width text has on a page: the sheet (595 pt) less the converter's margins and the page's 2.5em on each side.
_TEXT_WIDTH = 595 - 2 * 28.35 - 2 * 2.5 * _EM
# The width a line is counted to hold when a page is filled: a fiftieth is left unused, so a line is counted full a little early and
# never late.
_CAREFUL_WIDTH = _TEXT_WIDTH * 0.98
# A bold letter is up to a tenth wider than the regular one.
_BOLD = 1.1

# Advance widths of Times New Roman in thousandths of the font size: the metrics of Times every engine prints the same. Against 491
# lines of the testbänk's PDFs the sum of these widths was within 0.6 % of the line.
_WIDTHS: dict[int, str] = {
  180: "'",
  250: " \u00a0,.",
  278: "ijlt/:;\\",
  333: "frI!()-[]’‘",
  350: "•",
  389: "sJ",
  400: "°",
  408: '"',
  444: "acez?”“",
  500: "bdghknopquvxy0123456789#$*_§€£\u2013",
  556: "FPS",
  564: "+<=>−×±",
  611: "ELTZ",
  667: "BCR",
  722: "wADGHKNOQUVXY",
  750: "½",
  778: "m&",
  833: "%",
  889: "M",
  921: "@",
  944: "W",
  1000: "…\u2014",
}
_LETTER_WIDTHS = {letter: width for width, letters in _WIDTHS.items() for letter in letters}
# Letters with a mark print as wide as the letter under it.
_MARKED = {
  "a": "åäáàâ",
  "o": "öóòôø",
  "e": "éèêë",
  "u": "üú",
  "i": "íï",
  "c": "ç",
  "n": "ñ",
  "A": "ÅÄÁÀ",
  "O": "ÖÓØ",
  "E": "ÉÈ",
  "U": "Ü",
  "C": "Ç",
  "N": "Ñ",
}
_LETTER_WIDTHS |= {marked: _LETTER_WIDTHS[plain] for plain, letters in _MARKED.items() for marked in letters}


def _text_width(text: str, font_size: float) -> float:
  """Width of a text in points at a font size; a character the table lacks counts as the widest letter."""
  thousandths = sum(_LETTER_WIDTHS.get(character, 1000) for character in unicodedata.normalize("NFC", text))
  return (thousandths / 1000) * font_size


# The header of every page: two lines (name, organisation number), a rule, the space under it.
_PAGE_HEADER = PrintBox(0, 2 * _HEADER_FONT * _EM * _NORMAL_LINE + 0.25 * _HEADER_FONT * _EM + _PX, 1.5 * _HEADER_FONT * _EM)


class _Heading(NamedTuple):
  font: float
  top: float
  bottom: float


_HEADINGS = {"h1": _Heading(1.6, 0, 0.5), "h2": _Heading(1.25, 1.5, 0.5), "h3": _Heading(1.05, 1.2, 0.4), "h4": _Heading(1, 1, 0.3)}


# Reading the generated markup


@dataclass
class _Element:
  tag: str
  attrs: str = ""
  children: "list[_Node]" = field(default_factory=list)


type _Node = _Element | str

_TOKEN = re.compile(r"""</([\w:.-]+)\s*>|<([\w:.-]+)((?:\s+[\w:.-]+="[^"]*")*)\s*(/?)>|([^<]+)""", re.ASCII)


def _parse(markup: str) -> list[_Node]:
  """The generator's own markup as a tree. It is well-formed by construction (xml.py): every attribute is double-quoted and `<`, `>`
  and `"` never appear unescaped inside one, so tags can be read with one expression."""
  root = _Element("")
  opened = [root]
  for match in _TOKEN.finditer(markup):
    closing, opening, attrs, self_closed, text = match.groups()
    if text is not None:
      opened[-1].children.append(text)
    elif opening is not None:
      element = _Element(opening, attrs or "")
      opened[-1].children.append(element)
      if not self_closed:
        opened.append(element)
    elif closing is not None and len(opened) > 1:
      opened.pop()
  return root.children


_BLOCK_TAGS = frozenset({"h1", "h2", "h3", "h4", "p", "table", "div"})


def _holds_block(node: _Node) -> bool:
  return isinstance(node, _Element) and (node.tag in _BLOCK_TAGS or any(_holds_block(child) for child in node.children))


def _has_class(element: _Element, name: str) -> bool:
  match = re.search(r'\sclass="([^"]*)"', element.attrs)
  return match is not None and name in match[1].split()


def _unescaped(text: str) -> str:
  return text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&amp;", "&")


def _forced_lines(nodes: Iterable[_Node]) -> list[str]:
  """The text of inline content as the lines it is forced into: one per <br/>."""
  lines = [""]

  def walk(node: _Node) -> None:
    if isinstance(node, str):
      lines[-1] += _unescaped(node)
    elif node.tag == "br":
      lines.append("")
    else:
      for child in node.children:
        walk(child)

  for node in nodes:
    walk(node)
  # Ordinary white space only: a no-break space is part of its word.
  return [re.sub(r"[ \t\r\n]+", " ", line).strip(" ") for line in lines]


def _wrapped_lines(nodes: Sequence[_Node], width: float, font_size: float) -> int:
  """Printed lines of inline content in a column `width` points wide: words are set until the next one does not fit, as the converter
  sets them. A line is divided at spaces only, so a text the converter also divides at a hyphen is counted a line too long sooner than
  a line too short; a word wider than the column counts the lines it would fill."""
  space = _text_width(" ", font_size)
  lines = 0
  for line in _forced_lines(nodes):
    lines += 1
    used = 0.0
    for word in line.split(" "):
      word_width = _text_width(word, font_size)
      if used > 0 and used + space + word_width > width:
        lines += 1
        used = 0
      if used > 0:
        used += space + word_width
        continue
      # The word begins a line; one wider than the column fills several.
      further = max(0, math.ceil(word_width / width) - 1)
      lines += further
      used = word_width - further * width
  return lines


def _added(widths: Iterable[float]) -> float:
  """The plain running sum of the TS: sum() compensates the rounding of floats."""
  total = 0.0
  for width in widths:
    total += width
  return total


def _rows_in(nodes: Iterable[_Node]) -> list[_Element]:
  rows: list[_Element] = []
  for node in nodes:
    if isinstance(node, _Element):
      rows += [node] if node.tag == "tr" else _rows_in(node.children)
  return rows


def _table_box(table: _Element, line_width: float) -> PrintBox:
  rows = [(row, [cell for cell in row.children if isinstance(cell, _Element) and cell.tag in ("th", "td")]) for row in _rows_in(table.children)]
  font = _CELL_FONT * _EM
  # Figures never wrap (td.num is nowrap): each figure column is as wide as its widest figure, counted bold, and the padding to its
  # right. A label wraps in what the figure columns leave of the table's width.
  figure_columns: list[float] = []
  for _, cells in rows:
    for column, cell in enumerate(cell for cell in cells if _has_class(cell, "num")):
      widest = max(_text_width(line, font) * _BOLD for line in _forced_lines(cell.children)) + 0.4 * font
      if column == len(figure_columns):
        figure_columns.append(0)
      figure_columns[column] = max(figure_columns[column], widest)
  label_width = max(line_width / 4, line_width - _added(figure_columns) - 0.4 * font)
  height = 0.0
  for row, cells in rows:
    lines = max((1, *(_wrapped_lines(cell.children, label_width / _BOLD, font) for cell in cells if not _has_class(cell, "num"))))
    height += lines * font * _NORMAL_LINE + 2 * 0.15 * font
    if _has_class(row, "subtotal"):
      height += _PX
    if _has_class(row, "total"):
      height += 4 * _PX
    if _has_class(row, "section"):
      height += 0.8 * font
  return PrintBox(0, height, 1.2 * _EM)


def measure_markup(markup: str, line_width: float = _CAREFUL_WIDTH) -> list[PrintBox]:
  """The boxes the converter stacks for a piece of the generator's markup: one per heading, paragraph and table, and one per run of
  text that sits in no block of its own. An inline element around blocks (a fact holding paragraphs) is seen through. `line_width` is
  the width a line is counted to hold: the careful one unless the caller wants the likeliest height."""
  boxes: list[PrintBox] = []
  inline: list[_Node] = []

  def close_inline() -> None:
    if any(_forced_lines(inline)):
      boxes.append(PrintBox(0, _wrapped_lines(inline, line_width, _EM) * _EM * _NORMAL_LINE, 0))
    inline.clear()

  def visit(nodes: Iterable[_Node]) -> None:
    for node in nodes:
      if isinstance(node, str) or not _holds_block(node):
        inline.append(node)
        continue
      close_inline()
      if heading := _HEADINGS.get(node.tag):
        font = heading.font * _EM
        lines = _wrapped_lines(node.children, line_width / _BOLD, font)
        boxes.append(PrintBox(heading.top * font, lines * font * _NORMAL_LINE, heading.bottom * font))
      elif node.tag == "p":
        boxes.append(PrintBox(0, _wrapped_lines(node.children, line_width, _EM) * 1.35 * _EM, 0.8 * _EM))
      elif node.tag == "table":
        boxes.append(_table_box(node, line_width))
      else:
        visit(node.children)
        close_inline()

  visit(_parse(markup))
  close_inline()
  return boxes


# Dividing a section into pages


def _stacked_height(boxes: Sequence[PrintBox]) -> float:
  """Height of boxes stacked the CSS way: adjoining margins collapse into the larger one."""
  total = 0.0
  for index, box in enumerate(boxes):
    total = total + box.height + (max(boxes[index - 1].bottom, box.top) if index else 0)
  return total


def page_height(blocks: Iterable[PrintBlock]) -> float:
  """What a page takes of its first sheet, down to the foot of its last element: padding, header, content."""
  return _PAGE_PADDING + _stacked_height([_PAGE_HEADER, *(box for block in blocks for box in block.boxes)])


def _page(blocks: Sequence[PrintBlock]) -> PrintPage:
  html = "\n".join(block.html for block in blocks)
  if page_height(blocks) <= SHEET_HEIGHT:
    return PrintPage(html)
  likely = _PAGE_PADDING + _stacked_height([_PAGE_HEADER, *measure_markup(html, _TEXT_WIDTH)])
  return PrintPage(html, max(1, math.ceil(likely / SHEET_HEIGHT)))


def paginate(blocks: Iterable[PrintBlock]) -> list[PrintPage]:
  """Pages for a run of blocks, each filled until the next block would pass the foot of the sheet. A block is never divided: one that
  is taller than a sheet gets a page of its own, and that page counts the sheets it is likely to fill, so that the pages after it
  carry their own sheet's number. That count is taken from the block's likeliest height (lines at their full width), not from the
  careful one a page is filled by."""
  pages: list[PrintPage] = []
  current: list[PrintBlock] = []
  for block in blocks:
    if current and page_height([*current, block]) > SHEET_HEIGHT - _SPARE:
      pages.append(_page(current))
      current = []
    current.append(block)
  return [*pages, _page(current)] if current else pages


def print_block(html: str) -> PrintBlock:
  """A block from markup, measured."""
  return PrintBlock(html, measure_markup(html))
