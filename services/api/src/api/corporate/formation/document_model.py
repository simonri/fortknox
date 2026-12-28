"""A small, format-neutral model of a formation document (bolagsordning, board minutes, aktiebok, answer sheet, ...; port
of src/lib/formation/document-model.ts). Builders in `documents/` produce it from the founder's answers; `docx.py` and
`pdf.py` render the same model, so the Word and PDF copies never drift."""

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
