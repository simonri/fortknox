"""A small, format-neutral model of a formation document (bolagsordning, board minutes, aktiebok, answer sheet, ...; port
of src/lib/formation/document-model.ts). Builders in `documents/` produce it from the founder's answers; `docx.py` and
`pdf.py` render the same model, so the Word and PDF copies never drift."""

from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict


class HeadingBlock(TypedDict):
  kind: Literal["heading"]
  text: str


class ParagraphBlock(TypedDict):
  kind: Literal["paragraph"]
  text: str
  muted: NotRequired[bool]
  bold: NotRequired[bool]


class ListBlock(TypedDict):
  kind: Literal["list"]
  items: list[str]
  ordered: NotRequired[bool]


class TableBlock(TypedDict):
  kind: Literal["table"]
  head: list[str]
  rows: list[list[str]]
  widths: NotRequired[list[float]]


class FieldRow(TypedDict):
  label: str
  value: str


class FieldsBlock(TypedDict):
  kind: Literal["fields"]
  rows: list[FieldRow]


class SignaturePerson(TypedDict):
  name: str
  caption: NotRequired[str]


class SignaturesBlock(TypedDict):
  kind: Literal["signatures"]
  people: list[SignaturePerson]


type DocBlock = HeadingBlock | ParagraphBlock | ListBlock | TableBlock | FieldsBlock | SignaturesBlock


class FormationDocument(TypedDict):
  # File name stem, ASCII only: "bolagsordning", "styrelseprotokoll".
  slug: str
  title: str
  # One muted line under the title: the company name proposal and date.
  subtitle: NotRequired[str]
  blocks: list[DocBlock]
  # A note printed at the foot of every page, e.g. that a draft needs review.
  footer: NotRequired[str]


def heading(text: str) -> HeadingBlock:
  return {"kind": "heading", "text": text}


def paragraph(text: str) -> ParagraphBlock:
  return {"kind": "paragraph", "text": text}


def muted_paragraph(text: str) -> ParagraphBlock:
  return {"kind": "paragraph", "text": text, "muted": True}


def bold_paragraph(text: str) -> ParagraphBlock:
  return {"kind": "paragraph", "text": text, "bold": True}


def bullets(items: Sequence[str]) -> ListBlock:
  return {"kind": "list", "items": list(items)}


def numbered(items: Sequence[str]) -> ListBlock:
  return {"kind": "list", "items": list(items), "ordered": True}


def table(head: list[str], rows: list[list[str]], widths: list[float]) -> TableBlock:
  return {"kind": "table", "head": head, "rows": rows, "widths": widths}


def fields(*rows: tuple[str, str]) -> FieldsBlock:
  """Label and value pairs."""
  return {"kind": "fields", "rows": [{"label": label, "value": value} for label, value in rows]}


def signatures(people: Sequence[SignaturePerson]) -> SignaturesBlock:
  return {"kind": "signatures", "people": list(people)}
