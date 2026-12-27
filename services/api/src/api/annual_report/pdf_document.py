"""The årsredovisning as a printable document: sections of text blocks and rows, laid out by
templates/annual_report/arsredovisning.html. Both frameworks build theirs from the parts here
(arsredovisning_pdf.py, arsredovisning_k3_pdf.py), so K2 and K3 documents look alike."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from api.annual_report.pdf_format import format_pdf_kronor
from api.annual_report.signature_pages import (
  CERTIFICATE_SIGNER,
  CERTIFICATE_SIGNER_LINE,
  PAPER_COPY_CERTIFICATION,
  ArsredovisningPdfMode,
  draft_certificate_note,
  e_signing_certificate_note,
)
from api.common.pdf.render import render_html, render_pdf
from api.money import Number

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_TEMPLATE = "annual_report/arsredovisning.html"

BLANK_DATE = "____________________"


@dataclass(frozen=True)
class Text:
  """A paragraph; `style` is its CSS class."""

  kind: ClassVar[str] = "text"
  text: str
  style: str = "paragraph"


@dataclass(frozen=True)
class Cell:
  text: str
  style: str = "label"
  # Points the label is indented.
  indent: int = 0


@dataclass(frozen=True)
class Row:
  kind: ClassVar[str] = "row"
  cells: list[Cell]
  style: str = "row"


@dataclass(frozen=True)
class Group:
  """Blocks that belong together in a box of their own."""

  kind: ClassVar[str] = "group"
  blocks: list["Block"]
  style: str = "group"


type Block = Text | Row | Group


@dataclass(frozen=True)
class Section:
  """A part of the document: it starts on a new page and names its pages in the footer."""

  label: str
  blocks: list[Block]


@dataclass(frozen=True)
class ArsredovisningDocument:
  # The running header: the company to the left, the document to the right.
  header_left: str
  header_right: str
  sections: list[Section]
  # Drawn across every page, continuation pages included.
  watermark: str | None = None


def render_arsredovisning_html(document: ArsredovisningDocument) -> str:
  return render_html(_TEMPLATE, {"document": document}, [TEMPLATES_DIR])


async def render_arsredovisning_document(document: ArsredovisningDocument) -> bytes:
  return await render_pdf(_TEMPLATE, {"document": document}, [TEMPLATES_DIR])


def heading(text: str) -> Text:
  return Text(text, "section-title")


def amount_row(label: str, amount: Number, style: str = "row") -> Row:
  return Row([Cell(label), Cell(format_pdf_kronor(amount), "amount")], style)


def header_row(*labels: str) -> Row:
  return Row([Cell(labels[0]), *(Cell(label, "amount") for label in labels[1:])], "table-header")


def statement_rows(rows: Iterable[Mapping[str, Any]], has_previous: bool) -> list[Block]:
  """ÅRL post-level statement rows with a jämförelseår column. Headings carry no amounts; totals get the bordered bold
  style. The previous-year column stays empty for the company's first fiscal year."""
  blocks: list[Block] = []
  for line in rows:
    label = Cell(line["label"], indent=(line.get("indent") or 0) * 12)
    if line.get("is_heading"):
      blocks.append(Row([label], "statement-heading"))
      continue
    previous = format_pdf_kronor(line["previous"] or 0) if has_previous else ""
    cells = [label, Cell(format_pdf_kronor(line["current"] or 0), "amount"), Cell(previous, "amount")]
    blocks.append(Row(cells, "total-row" if line.get("is_total") else "row"))
  return blocks


def statement_sections(data: Mapping[str, Any]) -> list[Section]:
  """Resultaträkning and balansräkning: ÅRL post level, no account numbers."""
  period, previous, balance = data["fiscal_period"], data["previous_period"], data["balansrakning"]
  has_previous = previous is not None
  return [
    Section(
      "Resultaträkning",
      [
        heading("Resultaträkning (kr)"),
        header_row("Post", period["name"], previous["name"] if previous else ""),
        *statement_rows(data["resultatrakning"], has_previous),
      ],
    ),
    Section(
      "Balansräkning",
      [
        heading("Tillgångar (kr)"),
        header_row("Post", period["period_end"], previous["period_end"] if previous else ""),
        *statement_rows(balance["assets"], has_previous),
        heading("Eget kapital och skulder (kr)"),
        *statement_rows(balance["equity_liabilities"], has_previous),
      ],
    ),
  ]


def notes_section(notes: Iterable[Mapping[str, Any]]) -> Section:
  return Section(
    "Noter",
    [
      heading("Noter"),
      *(Group([Text(f"Not {note['number']}: {note['title']}", "note-title"), Text(note["body"], "note-body")], "note") for note in notes),
    ],
  )


@dataclass(frozen=True)
class MeetingWords:
  """What the form calls the meeting that adopts the statements, and itself."""

  # In its definite form: "årsstämman".
  meeting: str = "årsstämman"
  meeting_noun: str = "årsstämma"
  entity: str = "bolagets"


def certificate_section(data: Mapping[str, Any], mode: ArsredovisningPdfMode, words: MeetingWords) -> Section:
  """Fastställelseintyg: required by ÅRL 8 kap. 3 § for Bolagsverket filing. The intyg confirms that the income statement
  and balance sheet have been adopted at the AGM and reports the AGM's resolution on resultatdisposition; Bolagsverket
  rejects submissions that lack it. It is signed by a styrelseledamot or the verkställande direktör (CERTIFICATE_SIGNER).

  The body refers to the AGM's RESOLUTION (stämmobeslut), not the board's proposal; the board proposes in
  förvaltningsberättelsen but the AGM votes, and it is the vote that must be certified.

  A draft states that the intyg is filled in after the AGM and prints its text only once the AGM date is recorded, never
  a blank date or signature line."""
  report = data["forvaltningsberattelse"]
  meeting, office = words.meeting, data["company"]["registered_office"]
  meeting_title = meeting[0].upper() + meeting[1:]
  agm_date = BLANK_DATE if report["agm_date"] is None else report["agm_date"]

  decision = None
  if report["agm_disposition_outcome"] == "proposal_approved":
    decision = f"{meeting_title} beslutade att godkänna styrelsens förslag: {report['resultatdisposition']}"
  elif report["agm_disposition_outcome"] == "alternative_decision":
    decision = report["agm_disposition_decision"]
  if decision is None:
    decision = f"{meeting_title}s beslut har ännu inte registrerats."

  blocks: list[Block] = [heading("Fastställelseintyg")]
  if mode == "draft":
    blocks.append(Text(draft_certificate_note(meeting), "draft-note"))
  elif mode == "e_signing":
    blocks.append(Text(e_signing_certificate_note(meeting), "draft-note"))
  if mode == "signing" or report["agm_date"]:
    blocks.append(
      Text(
        f"Undertecknad {CERTIFICATE_SIGNER}, närvarande vid {meeting}, intygar härmed att resultaträkningen och balansräkningen "
        + f"har fastställts på {words.meeting_noun} den {agm_date} och att {meeting} beslutade om disposition av {words.entity} "
        + "resultat i enlighet med vad som anges nedan."
      )
    )
    if mode == "signing":
      blocks.append(Text(PAPER_COPY_CERTIFICATION))
    blocks += [
      Text(
        "Jag intygar också att årsredovisningen ger en rättvisande bild av företagets ställning och resultat samt att "
        + "förvaltningsberättelsen ger en rättvisande översikt över utvecklingen av företagets verksamhet, ställning och resultat."
      ),
      heading("Stämmans beslut om resultatdisposition"),
      Text(decision),
    ]
  if mode == "signing":
    blocks += [
      Row([Cell(" ", "slot"), Cell(CERTIFICATE_SIGNER_LINE, "certificate-signer")], "signature-line"),
      Text(f"{place_prefix(office)}datum: {agm_date}", "certificate-date"),
    ]
  return Section("Fastställelseintyg", blocks)


def place_prefix(registered_office: str | None) -> str:
  """The säte before a date: "Stockholm, "."""
  return f"{registered_office}, " if registered_office else ""


def disposition_rows(rows: Sequence[tuple[str, Number, bool]]) -> list[Block]:
  """The resultatdisposition's amounts: (label, amount, whether it is a sum)."""
  return [amount_row(label, amount, "total-row" if is_total else "row") for label, amount, is_total in rows]
