"""The K2 årsredovisning PDF (src/lib/bokslut/arsredovisning/arsredovisning-pdf.tsx), and the parts the K3 document
shares."""

from collections.abc import Mapping
from typing import Any

from api.annual_report.equity_specification_pdf import equity_specification_block
from api.annual_report.ixbrl.whole_kronor import round_thousands
from api.annual_report.pdf_document import (
  ArsredovisningDocument,
  Block,
  Cell,
  MeetingWords,
  Row,
  Section,
  Text,
  amount_row,
  certificate_section,
  disposition_rows,
  heading,
  header_row,
  notes_section,
  render_arsredovisning_document,
  statement_sections,
)
from api.annual_report.pdf_format import format_pdf_kronor
from api.annual_report.signature_pages import ArsredovisningPdfMode
from api.annual_report.signatures_pdf import signatures_blocks
from api.annual_report.types import ArsredovisningData
from api.common.invariants.org_number import format_org_number_display
from api.common.pdf.number_text import pdf_text_deep
from api.money import Number, to_double
from api.salary.js_format import js_to_fixed

_FORENING_WORDS = MeetingWords("föreningsstämman", "föreningsstämma", "föreningens")


def _member_amount(amount: Number | None, unanswered: str) -> str:
  """An ÅRL 6 kap. 3 § amount: an entered 0 is the statutory "inga", an unanswered one (None) prints `unanswered` so the
  document never states a fact the user did not give."""
  if amount is None:
    return unanswered
  return "inga" if amount == 0 else f"{format_pdf_kronor(amount)} kr"


def cover_section(data: Mapping[str, Any], subtitle: list[Block]) -> Section:
  company = data["company"]
  office = company["registered_office"]
  return Section(
    "Försättssida",
    [
      Text("Årsredovisning", "title"),
      *subtitle,
      Text(company["name"]),
      Text(f"Organisationsnummer: {format_org_number_display(company['org_number'])}"),
      *([Text(f"Säte: {office}")] if office else []),
    ],
  )


def fiscal_year_line(data: Mapping[str, Any]) -> str:
  return f"för räkenskapsåret {data['fiscal_period']['period_start']} till {data['fiscal_period']['period_end']}"


def header_left(data: Mapping[str, Any]) -> str:
  return f"{data['company']['name']} · {format_org_number_display(data['company']['org_number'])}"


def business_blocks(report: Mapping[str, Any]) -> list[Block]:
  return [
    heading("Förvaltningsberättelse"),
    heading("Verksamhet"),
    Text(report["description"]),
    heading("Väsentliga händelser under räkenskapsåret"),
    Text(report["important_events"]),
  ]


KONTROLLBALANS_BLOCKS: tuple[Block, ...] = (
  heading("Kontrollbalansräkning"),
  Text("Kontrollbalansräkning har upprättats under räkenskapsåret enligt ABL 25 kap."),
)


def flerarsoversikt_blocks(report: Mapping[str, Any]) -> list[Block]:
  """The flerårsöversikt, in thousands of kronor when the year chose that: the figures the iXBRL document tags
  (round_thousands), so the two agree."""
  tkr = report.get("flerarsoversikt_tkr") is True

  def amount(kronor: Number) -> Cell:
    return Cell(format_pdf_kronor(round_thousands(kronor) if tkr else kronor), "amount")

  return [
    heading(f"Flerårsöversikt ({'tkr' if tkr else 'kr'})"),
    header_row("År", "Nettoomsättning", "Resultat e.fin.poster", "Soliditet (%)"),
    *(
      Row(
        [
          Cell(row["year"]),
          amount(row["net_revenue"]),
          amount(row["result_after_financial"]),
          Cell("-" if row["soliditet_pct"] is None else js_to_fixed(to_double(row["soliditet_pct"]), 1), "amount"),
        ]
      )
      for row in report["flerarsoversikt"]
    ),
  ]


def _member_blocks(data: Mapping[str, Any]) -> list[Block]:
  """The ÅRL 6 kap. 3 § member disclosures of an ekonomisk förening."""
  member = data["forvaltningsberattelse"].get("member_disclosures")
  if not member:
    return []
  forlagsinsatser = next((row for row in data["balansrakning"]["equity_liabilities"] if row.get("semantic_key") == "balance_sheet_forlagsinsatser"), None)
  has_forlagsinsatser = forlagsinsatser is not None and (forlagsinsatser["current"] or 0) != 0
  missing = "uppgift saknas"
  return [
    heading("Medlemmar och insatser"),
    Text(f"Väsentliga förändringar i medlemsantalet: {(member['member_count_change'] or '').strip() or missing}"),
    Text(
      "Insatsbelopp som ska återbetalas under nästa räkenskapsår (EFL 10 kap. 11 och 16 §§): " + _member_amount(member["insatser_repayable_next_year"], missing)
    ),
    Text(f"Rätt till utdelning som gjorda förlagsinsatser medför: {(member['forlagsinsatser_dividend_right'] or '').strip() or missing}"),
    Text(
      "Förlagsinsatser som har sagts upp och ska lösas in under de nästkommande två räkenskapsåren: "
      + _member_amount(member["forlagsinsatser_redeemable_two_years"], missing if has_forlagsinsatser else "inga")
    ),
  ]


def _equity_blocks(data: Mapping[str, Any]) -> list[Block]:
  """ÅRL 6 kap. 2 § andra stycket: the changes against last year's balance sheet. A version saved before the
  specification keeps its year-end list, and one saved before the K2 taxonomy's row labels keeps the labels it was signed
  with (row_labels)."""
  specification = data.get("equity_specification")
  if specification:
    return [equity_specification_block(specification["current"], framework=specification.get("row_labels") or "k3")]
  return [amount_row(row["label"], row["amount"]) for row in data["forvaltningsberattelse"]["egen_kapital_changes"]]


def arsredovisning_document(report_data: ArsredovisningData, mode: ArsredovisningPdfMode = "draft") -> ArsredovisningDocument:
  """`mode` is 'signing' for a version locked for signature (blank lines to fill in by hand), 'draft' otherwise: see
  signature_pages.py."""
  # The typed texts (förvaltningsberättelse, resultatdisposition, notes) print with the ASCII hyphen-minus the amounts
  # have, made so here once.
  data: Mapping[str, Any] = pdf_text_deep(report_data)
  report = data["forvaltningsberattelse"]
  # An ekonomisk förening adopts the statements at its ordinarie föreningsstämma (EFL 6 kap. 9-10 §§), owns no share
  # capital and must add the ÅRL 6 kap. 3 § member disclosures to förvaltningsberättelsen.
  is_forening = data["company"]["entity_type"] == "ekonomisk_forening"
  words = _FORENING_WORDS if is_forening else MeetingWords()
  amounts = report["resultatdisposition_amounts"]

  management_report: list[Block] = [
    *business_blocks(report),
    *(KONTROLLBALANS_BLOCKS if report["kontrollbalans_required"] else ()),
    *flerarsoversikt_blocks(report),
    *(_member_blocks(data) if is_forening else []),
    heading("Förändring av eget kapital (kr)"),
    *_equity_blocks(data),
    heading("Förslag till resultatdisposition"),
    Text(report["resultatdisposition"]),
    *disposition_rows(
      [
        ("Balanserat resultat", amounts["retained_earnings"], False),
        # Fri överkursfond is an aktiebolag post (ÅRL 5 kap. 14 §); a förening has no överkurs and the row is omitted.
        *([] if is_forening else [("Fri överkursfond", amounts["share_premium_reserve"], False)]),
        ("Årets resultat", amounts["current_year_result"], False),
        (f"Summa till {words.meeting}s förfogande", amounts["total"], True),
        ("Föreslagen vinstutdelning" if is_forening else "Föreslagen utdelning", -amounts["proposed_dividend"], False),
        ("Balanseras i ny räkning", amounts["carried_forward"], True),
      ]
    ),
  ]
  return ArsredovisningDocument(
    header_left=header_left(data),
    header_right=f"Årsredovisning {data['fiscal_period']['name']}{' (utkast)' if mode == 'draft' else ''}",
    sections=[
      cover_section(data, [Text(fiscal_year_line(data), "subtitle")]),
      Section("Förvaltningsberättelse", management_report),
      *statement_sections(data),
      notes_section(data["noter"]),
      # A version locked for signature keeps the blank lines the board fills in by hand; a draft prints who is
      # registered and a note instead.
      Section("Underskrifter", [heading("Underskrifter"), *signatures_blocks(data, mode)]),
      certificate_section(data, mode, words),
    ],
  )


async def render_arsredovisning_pdf(data: ArsredovisningData, mode: ArsredovisningPdfMode = "draft") -> bytes:
  return await render_arsredovisning_document(arsredovisning_document(data, mode))
