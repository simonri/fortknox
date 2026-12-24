"""The K3 årsredovisning PDF (BFNAR 2012:1) (src/lib/bokslut/arsredovisning/arsredovisning-k3-pdf.tsx).

Extends the K2 document with:
- Kassaflödesanalys (K3 ch. 7), when the report carries one
- Förändring av eget kapital (ÅRL 6 kap. 2 § andra stycket, K3 6.3): in förvaltningsberättelsen by default, or as a
  statement of its own (K3 3.10 allows both) when the specification's placement says so.
"""

from collections.abc import Mapping
from typing import Any

from api.annual_report.arsredovisning_pdf import (
  KONTROLLBALANS_BLOCKS,
  business_blocks,
  cover_section,
  fiscal_year_line,
  flerarsoversikt_blocks,
  header_left,
)
from api.annual_report.equity_specification_pdf import equity_specification_block
from api.annual_report.pdf_document import (
  ArsredovisningDocument,
  Block,
  Group,
  MeetingWords,
  Section,
  Text,
  amount_row,
  certificate_section,
  disposition_rows,
  heading,
  notes_section,
  render_arsredovisning_document,
  statement_sections,
)
from api.annual_report.signature_pages import ArsredovisningPdfMode
from api.annual_report.signatures_pdf import signatures_blocks
from api.annual_report.types import ArsredovisningData
from api.common.pdf.number_text import pdf_text_deep

# While the K3 release flag is off (k3-release.ts) completeness classifies every K3 report as AR-K3-DRAFT-ONLY, so the
# PDF must say so on every page, not just in a cover banner. A released document (k3_release 'final') carries none.
K3_DRAFT_WATERMARK = "GRANSKNINGSUTKAST"


def _disclosure_blocks(data: Mapping[str, Any]) -> list[Block]:
  """The förvaltningsberättelse texts the disclosure matrix adds, and the kontrollbalansräkning unless the matrix
  already states it."""
  items = data.get("k3_forvaltningsberattelse") or []
  blocks: list[Block] = []
  for item in items:
    blocks += [heading(item["heading"]), Text(item["text"])]
  if data["forvaltningsberattelse"]["kontrollbalans_required"] and all(item["concept"] != "Kontrollbalansrakning" for item in items):
    blocks += KONTROLLBALANS_BLOCKS
  return blocks


def _cash_flow_section(statement: Mapping[str, Any]) -> Section:
  operating, investing, financing = statement["lopande"], statement["investerings"], statement["finansierings"]
  reconciliation = statement["reconciliation"]
  blocks: list[Block] = [
    heading("Kassaflödesanalys (kr)"),
    Text("Indirekt metod enligt BFNAR 2012:1 kap 7.", "method"),
    heading("Den löpande verksamheten"),
    amount_row("Resultat efter finansiella poster", operating["resultat_efter_finansiella_poster"]),
    amount_row("Justeringar för avskrivningar", operating["avskrivningar"]),
    amount_row("Övriga ej-kassaflödespåverkande poster", operating["ovriga_ej_kassaflodesposter"]),
    amount_row("Förändring av kortfristiga fordringar", operating["delta_kortfristiga_fordringar"]),
    amount_row("Förändring av varulager", operating["delta_varulager"]),
    amount_row("Förändring av kortfristiga skulder", operating["delta_kortfristiga_skulder"]),
    amount_row("Betald inkomstskatt", operating["skatt_betald"]),
  ]
  if operating["koncernbidrag"] != 0:
    blocks.append(amount_row("Koncernbidrag", operating["koncernbidrag"]))
  if operating["ovriga_poster"] != 0:
    blocks.append(amount_row(f"Övriga poster (konto {', '.join(statement['unclassified_accounts'])})", operating["ovriga_poster"]))
  blocks += [
    amount_row("Kassaflöde från den löpande verksamheten", operating["total"], "subtotal-row"),
    heading("Investeringsverksamheten"),
    amount_row("Förvärv av anläggningstillgångar", investing["forvarv_anlaggningar"]),
    amount_row("Avyttring av anläggningstillgångar", investing["avyttring_anlaggningar"]),
  ]
  if investing["kortfristiga_placeringar"] != 0:
    blocks.append(amount_row("Förändring av kortfristiga placeringar", investing["kortfristiga_placeringar"]))
  reconciled: list[Block] = [
    Text("Avstämning mot likvida medel (19xx)", "note-title"),
    amount_row("Ingående saldo", reconciliation["opening_cash_1xxx"]),
    amount_row("Utgående saldo", reconciliation["closing_cash_1xxx"]),
    amount_row("Faktisk förändring", reconciliation["delta_actual"]),
  ]
  if not reconciliation["is_reconciled"]:
    reconciled.append(amount_row("Avvikelse: kontrollera bokföringen", reconciliation["mismatch_amount"], "row mismatch"))
  blocks += [
    amount_row("Kassaflöde från investeringsverksamheten", investing["total"], "subtotal-row"),
    heading("Finansieringsverksamheten"),
    amount_row("Förändring av lån", financing["delta_lan"]),
    amount_row("Utdelningar till ägare", financing["utdelningar"]),
    amount_row("Nyemission", financing["nyemission"]),
    amount_row("Erhållna aktieägartillskott", financing["erhallna_aktieagartillskott"]),
    amount_row("Kassaflöde från finansieringsverksamheten", financing["total"], "subtotal-row"),
    amount_row("Årets kassaflöde", statement["total_cash_flow"], "total-row"),
    Group(reconciled, "reconciliation"),
  ]
  return Section("Kassaflödesanalys", blocks)


def _equity_statement_sections(data: Mapping[str, Any]) -> list[Section]:
  """Förändring av eget kapital as a statement of its own: both years. A version saved before the specification prints
  its statement as stored."""
  title = heading("Förändring av eget kapital (kr)")
  specification = data.get("equity_specification")
  if specification:
    if specification["placement"] != "separate_statement":
      return []
    years = [year for year in (specification["previous"], specification["current"]) if year]
    return [Section("Förändring av eget kapital", [title, *(equity_specification_block(year, caption=year["name"]) for year in years)])]
  stored = data.get("equity_changes_statement")
  if not stored:
    return []
  # The stored rows do not say which are sums: their labels do.
  rows = [amount_row(row["label"], row["amount"], "total-row" if row["label"].startswith("Summa") else "row") for row in stored["rows"]]
  return [Section("Förändring av eget kapital", [title, *rows])]


def arsredovisning_k3_document(report_data: ArsredovisningData, mode: ArsredovisningPdfMode = "draft") -> ArsredovisningDocument:
  """`mode` is 'signing' for a version locked for signature (blank lines to fill in by hand), 'draft' otherwise: see
  signature_pages.py. A K3 document can be locked only once K3 is released (k3-release.ts)."""
  data: Mapping[str, Any] = pdf_text_deep(report_data)
  report = data["forvaltningsberattelse"]
  amounts = report["resultatdisposition_amounts"]
  specification = data.get("equity_specification")
  equity: list[Block] = []
  if specification and specification["placement"] == "management_report":
    equity = [heading("Förändring av eget kapital (kr)"), equity_specification_block(specification["current"])]

  management_report: list[Block] = [
    *business_blocks(report),
    *_disclosure_blocks(data),
    *flerarsoversikt_blocks(report),
    *equity,
    heading("Förslag till resultatdisposition"),
    Text(report["resultatdisposition"]),
    *disposition_rows(
      [
        ("Balanserat resultat", amounts["retained_earnings"], False),
        ("Fri överkursfond", amounts["share_premium_reserve"], False),
        ("Årets resultat", amounts["current_year_result"], False),
        ("Summa till årsstämmans förfogande", amounts["total"], True),
        ("Föreslagen utdelning", -amounts["proposed_dividend"], False),
        ("Balanseras i ny räkning", amounts["carried_forward"], True),
      ]
    ),
  ]
  cash_flow = data.get("kassaflodesanalys")
  return ArsredovisningDocument(
    header_left=header_left(data),
    header_right=f"Årsredovisning {data['fiscal_period']['name']}",
    watermark=None if data.get("k3_release") == "final" else K3_DRAFT_WATERMARK,
    sections=[
      cover_section(data, [Text(fiscal_year_line(data), "subtitle-k3"), Text("Upprättad enligt K3 (BFNAR 2012:1)", "k3-banner")]),
      Section("Förvaltningsberättelse", management_report),
      *statement_sections(data),
      *([_cash_flow_section(cash_flow)] if cash_flow else []),
      *_equity_statement_sections(data),
      notes_section(data["noter"]),
      Section("Underskrifter", [heading("Underskrifter"), *signatures_blocks(data, mode)]),
      certificate_section(data, mode, MeetingWords()),
    ],
  )


async def render_arsredovisning_k3_pdf(data: ArsredovisningData, mode: ArsredovisningPdfMode = "draft") -> bytes:
  return await render_arsredovisning_document(arsredovisning_k3_document(data, mode))
