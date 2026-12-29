"""Renders a formation document as a .docx (Office Open XML) file with no dependency (port of src/lib/formation/docx.ts): a few XML parts in a
stored zip, which Word, Pages and LibreOffice all read. The founders edit these files (a bolagsordning, an aktieägaravtal), so the markup
stays plain: paragraphs, runs, one simple table style."""

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final

from api.corporate.formation.document_model import DocBlock, FormationDocument
from api.reports.zip_writer import ZipEntry, write_zip

_FONT: Final = "Arial"
_BODY_SIZE: Final = 21  # half-points: 10.5 pt
_HEADING_SIZE: Final = 24
_TITLE_SIZE: Final = 32
_MUTED: Final = "6B655C"

# Twips per centimetre (1 inch = 1440 twips = 2.54 cm).
_TWIPS_PER_CM: Final = 1440 / 2.54
_MARGIN_Y: Final = round(2.5 * _TWIPS_PER_CM)
_MARGIN_X: Final = round(2.54 * _TWIPS_PER_CM)
_HEADER_GAP: Final = round(1.25 * _TWIPS_PER_CM)
# A4 width (21 cm) minus the side margins.
_CONTENT_WIDTH: Final = round(21 * _TWIPS_PER_CM) - 2 * _MARGIN_X

_XML: Final = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_WORD_NS: Final = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_RELATIONSHIPS: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE: Final = "http://schemas.openxmlformats.org/package/2006"
_CONTENT_TYPE: Final = "application/vnd.openxmlformats-officedocument.wordprocessingml"


def _esc(text: str) -> str:
  return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _run(text: str, *, bold: bool = False, size: int = _BODY_SIZE, color: str | None = None) -> str:
  props = (
    f'<w:rFonts w:ascii="{_FONT}" w:hAnsi="{_FONT}" w:cs="{_FONT}"/>'
    + ("<w:b/>" if bold else "")
    + (f'<w:color w:val="{color}"/>' if color else "")
    + f'<w:sz w:val="{size}"/>'
  )
  # Line breaks inside one paragraph become <w:br/>.
  lines = "<w:br/>".join(f'<w:t xml:space="preserve">{_esc(line)}</w:t>' for line in text.split("\n"))
  return f"<w:r><w:rPr>{props}</w:rPr>{lines}</w:r>"


def _para(inner: str, *, after: int = 120, before: int = 0, indent: int = 0, keep_next: bool = False) -> str:
  props = (
    ("<w:keepNext/>" if keep_next else "")
    + f'<w:spacing w:before="{before}" w:after="{after}" w:line="276" w:lineRule="auto"/>'
    + (f'<w:ind w:left="{indent}" w:hanging="280"/>' if indent else "")
  )
  return f"<w:p><w:pPr>{props}</w:pPr>{inner}</w:p>"


def _row(cells: Sequence[str], widths: Sequence[int], *, bold: bool = False) -> str:
  drawn = (
    f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/></w:tcPr>{_para(_run(text, bold=bold), after=40, before=40)}</w:tc>'
    for text, width in zip(cells, widths, strict=True)
  )
  return f"<w:tr>{''.join(drawn)}</w:tr>"


def _table(head: Sequence[str] | None, rows: Sequence[Sequence[str]], fractions: Sequence[float]) -> str:
  total = sum(fractions)
  widths = [math.floor(f / total * _CONTENT_WIDTH) for f in fractions]
  border = (
    '<w:top w:val="single" w:sz="4" w:color="BFBAB2"/><w:bottom w:val="single" w:sz="4" w:color="BFBAB2"/>'
    + '<w:insideH w:val="single" w:sz="4" w:color="DDD8D0"/>'
  )
  return (
    f'<w:tbl><w:tblPr><w:tblW w:w="{_CONTENT_WIDTH}" w:type="dxa"/><w:tblBorders>{border}</w:tblBorders>'
    + '<w:tblCellMar><w:left w:w="80" w:type="dxa"/><w:right w:w="80" w:type="dxa"/></w:tblCellMar></w:tblPr>'
    + f"<w:tblGrid>{''.join(f'<w:gridCol w:w="{width}"/>' for width in widths)}</w:tblGrid>"
    + (_row(head, widths, bold=True) if head is not None else "")
    + "".join(_row(row, widths) for row in rows)
    + "</w:tbl>"
    + _para("")
  )


def _signature(name: str, caption: str | None) -> str:
  return (
    _para("", before=480, after=0)
    + _para(_run("_________________________________________"), after=0)
    + _para(_run(name, bold=True), after=0)
    + (_para(_run(caption, color=_MUTED)) if caption else "")
  )


def _block(block: DocBlock) -> str:
  match block["kind"]:
    case "heading":
      return _para(_run(block["text"], bold=True, size=_HEADING_SIZE), before=240, after=80, keep_next=True)
    case "paragraph":
      return _para(_run(block["text"], bold=block.get("bold", False), color=_MUTED if block.get("muted") else None))
    case "list":
      marks = (f"{number}." if block.get("ordered") else "•" for number in range(1, len(block["items"]) + 1))
      return "".join(_para(_run(f"{mark}\t{item}"), indent=560, after=60) for mark, item in zip(marks, block["items"], strict=True))
    case "table":
      widths = block.get("widths")
      return _table(block["head"], block["rows"], widths if widths and len(widths) == len(block["head"]) else [1] * len(block["head"]))
    case "fields":
      return _table(None, [[row["label"], row["value"]] for row in block["rows"]], [2, 3])
    case _:
      return "".join(_signature(person["name"], person.get("caption")) for person in block["people"])


def document_xml(doc: FormationDocument) -> str:
  subtitle = doc.get("subtitle")
  body = (
    _para(_run(doc["title"], bold=True, size=_TITLE_SIZE), after=60 if subtitle else 240)
    + (_para(_run(subtitle, color=_MUTED), after=240) if subtitle else "")
    + "".join(_block(block) for block in doc["blocks"])
  )
  footer = '<w:footerReference w:type="default" r:id="rIdFooter"/>' if doc.get("footer") else ""
  return (
    f'{_XML}<w:document xmlns:w="{_WORD_NS}" xmlns:r="{_RELATIONSHIPS}">'
    + f'<w:body>{body}<w:sectPr>{footer}<w:pgSz w:w="11906" w:h="16838"/>'
    + f'<w:pgMar w:top="{_MARGIN_Y}" w:right="{_MARGIN_X}" w:bottom="{_MARGIN_Y}" w:left="{_MARGIN_X}" '
    + f'w:header="{_HEADER_GAP}" w:footer="{_HEADER_GAP}" w:gutter="0"/>'
    + "</w:sectPr></w:body></w:document>"
  )


def _footer_xml(text: str) -> str:
  return f'{_XML}<w:ftr xmlns:w="{_WORD_NS}">{_para(_run(text, size=16, color=_MUTED), after=0)}</w:ftr>'


def _content_types(*, with_footer: bool) -> str:
  footer = f'<Override PartName="/word/footer1.xml" ContentType="{_CONTENT_TYPE}.footer+xml"/>' if with_footer else ""
  return (
    f'{_XML}<Types xmlns="{_PACKAGE}/content-types">'
    + '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    + '<Default Extension="xml" ContentType="application/xml"/>'
    + f'<Override PartName="/word/document.xml" ContentType="{_CONTENT_TYPE}.document.main+xml"/>{footer}</Types>'
  )


def _relationship(id_: str, kind: str, target: str) -> str:
  return (
    f'{_XML}<Relationships xmlns="{_PACKAGE}/relationships">' + f'<Relationship Id="{id_}" Type="{_RELATIONSHIPS}/{kind}" Target="{target}"/></Relationships>'
  )


# A fixed timestamp keeps the same answers producing the same bytes.
_ZIP_DATE: Final = datetime(2026, 1, 1, tzinfo=UTC)


async def render_docx(doc: FormationDocument) -> bytes:
  footer = doc.get("footer")
  parts = [
    ("[Content_Types].xml", _content_types(with_footer=bool(footer))),
    ("_rels/.rels", _relationship("rId1", "officeDocument", "word/document.xml")),
    ("word/document.xml", document_xml(doc)),
  ]
  if footer:
    parts += [("word/_rels/document.xml.rels", _relationship("rIdFooter", "footer", "footer1.xml")), ("word/footer1.xml", _footer_xml(footer))]
  entries = [ZipEntry(name, xml.encode()) for name, xml in parts]
  return b"".join([chunk async for chunk in write_zip(entries, date=_ZIP_DATE)])
