"""The K3 AB årsredovisning as an iXBRL 1.1 XHTML document, entry point K3 AB risbs 2021-10-31, revised 2026-08-31
(src/lib/bokslut/ixbrl/document/k3-document.ts).

The same envelope, title page, fastställelseintyg, flerårsöversikt, resultatdisposition, notes and signatures as the K2 document
(layout.py, sections.py), with what K3 has of its own, following Bolagsverket's official K3 example 3 (2021):
- allmän information without BeloppsformatList (not in K3) and with the amounts sentence tagged as MatEnhet;
- the förvaltningsberättelse in K3 concepts, the K3 3.7 items the disclosure matrix produces, and Kontrollbalansrakning;
- the specification of changes in equity per equity post (fscie concepts), where the report places it (K3 3.10);
- resultaträkning and balansräkning in the K3 forms' order and names (fisbn, fbs), K3's own posts included;
- the kassaflödesanalys (fcf) when the report includes one.

Every fact goes through the K3 registry: a concept outside the K3 risbs forms fails generation instead of reaching Bolagsverket."""

from api.annual_report.ixbrl.document.equity_table import EquityYearContexts, flow_fact, render_equity_table
from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.layout import Ctx, GeneratedIxbrl, assemble_xhtml, fmt_range, num_cell, register_contexts, section_row
from api.annual_report.ixbrl.document.print_model import PrintPage
from api.annual_report.ixbrl.document.sections import (
  emit_allman_information,
  render_cover_page,
  render_flerarsoversikt,
  render_notes,
  render_resultatdisposition,
  render_signatures,
)
from api.annual_report.ixbrl.document.statements import (
  K3_BALANSRAKNING_EGET_KAPITAL_SKULDER,
  K3_BALANSRAKNING_TILLGANGAR,
  K3_RESULTATRAKNING,
  render_statements,
  statement_head,
)
from api.annual_report.ixbrl.document.xml import el, escape_text, paragraphs, signed_sek
from api.annual_report.ixbrl.entry_points import get_entry_point
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, StatementTotals
from api.annual_report.ixbrl.k3_adapters import K3_CASH_FLOW_RESULT_LINES, k3_concept_amounts
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry, get_concept, get_registry
from api.annual_report.ixbrl.types import (
  IxbrlArsredovisningInput,
  IxbrlStatementRecords,
  K3CashFlowInput,
  K3CashFlowRow,
  K3EquityInput,
  K3IxbrlInput,
  read_statements,
)
from api.common.dates import add_days_iso
from api.common.invariants.org_number import format_org_number_display
from api.common.zod import js_trim
from api.money import Number

_SECTION_TITLES = {
  "lopande": "Den löpande verksamheten",
  "investering": "Investeringsverksamheten",
  "finansiering": "Finansieringsverksamheten",
}


def generate_k3_ixbrl_document(ixbrl: IxbrlArsredovisningInput) -> GeneratedIxbrl:
  entry_point = get_entry_point(ixbrl["entry_point_id"])
  if entry_point.regelverk != "K3":
    raise ValueError(f"generate_k3_ixbrl_document: entry point {entry_point.id} is not a K3 entry point")
  k3, previous_period = ixbrl.get("k3"), ixbrl["previous_period"]
  if not k3:
    raise ValueError("generate_k3_ixbrl_document: the input carries no K3 part (k3)")
  registry = get_registry(entry_point.registry_id)
  org_number = format_org_number_display(ixbrl["company"]["org_number"])
  writer = FactWriter(entry_point, registry, org_number)
  warnings = list(ixbrl["warnings"])
  ctx = register_contexts(writer, ixbrl)
  equity, separate = k3["equity"], k3["equity"]["placement"] == "separate_statement"
  # A separate equity statement shows the jämförelseår from its opening balance: the balance date before it, declared here when the
  # flerårsöversikt did not (the kassaflödesanalys tags its likvida medel there too).
  if separate and equity["previous"] and previous_period and not writer.has_context("balans2"):
    writer.add_instant_context("balans2", add_days_iso(previous_period["start"], -1))
  mapped = read_statements(ixbrl)
  rr, br = k3_concept_amounts(mapped.rr, mapped.br)
  records = IxbrlStatementRecords(rr, br, mapped.totals)

  emit_allman_information(writer, ixbrl, beloppsformat=False)
  pages: list[str | PrintPage] = [
    render_cover_page(writer, ixbrl, org_number, mat_enhet=True),
    _forvaltningsberattelse(writer, registry, ixbrl, k3, ctx, warnings),
    *render_statements(
      writer,
      ixbrl,
      records,
      ctx,
      resultatrakning=K3_RESULTATRAKNING,
      tillgangar=K3_BALANSRAKNING_TILLGANGAR,
      eget_kapital_skulder=K3_BALANSRAKNING_EGET_KAPITAL_SKULDER,
    ),
  ]
  if cash_flow := k3["cash_flow"]:
    pages.append(_cash_flow(writer, registry, ixbrl, cash_flow, mapped.totals, ctx))
  if separate and (statement := _equity(writer, registry, ixbrl, equity, ctx, warnings)):
    pages.append(statement)
  pages += render_notes(writer, registry, ixbrl, mapped.br, ctx, warnings)
  pages.append(render_signatures(writer, registry, ixbrl))
  return {"xhtml": assemble_xhtml(ixbrl, entry_point, writer, pages, org_number), "warnings": warnings}


def _forvaltningsberattelse(
  writer: FactWriter, registry: TaxonomyRegistry, ixbrl: IxbrlArsredovisningInput, k3: K3IxbrlInput, ctx: Ctx, warnings: list[str]
) -> str:
  fb = ixbrl["forvaltningsberattelse"]
  parts = [
    el("h2", {}, "Förvaltningsberättelse"),
    el("h3", {}, "Verksamheten"),
    el("h4", {}, "Allmänt om verksamheten"),
    writer.text_html("VerksamhetenArtInriktning", "period0", paragraphs(fb["allmant_om_verksamheten"])),
    el("h4", {}, "Väsentliga händelser under räkenskapsåret"),
    writer.text_html("ViktigaForhallandenVasentligaHandelser", "period0", paragraphs(fb["vasentliga_handelser"])),
  ]
  for item in k3["forvaltningsberattelse"]:
    if not js_trim(item["text"]):
      continue
    concept, text = item["concept"], paragraphs(item["text"])
    definition = get_concept(registry, concept) if concept else None
    taggable = definition is not None and definition.data_type == "xbrli:stringItemType" and definition.period_type == "duration"
    parts += [el("h4", {}, escape_text(item["heading"])), writer.text_html(concept, "period0", text) if concept and taggable else text]
    if concept and not taggable:
      warnings.append(f'Förvaltningsberättelsen: "{item["heading"]}" har inget K3-begrepp ({concept}) och lämnas otaggad.')
  if fb.get("kontrollbalansrakning_upprattad"):
    statement = "Kontrollbalansräkning har upprättats under räkenskapsåret enligt ABL 25 kap."
    parts += [el("h4", {}, "Kontrollbalansräkning"), el("p", {}, writer.text_plain("Kontrollbalansrakning", "period0", statement))]
  if flerars := render_flerarsoversikt(writer, fb["flerarsoversikt"], tkr=fb.get("flerarsoversikt_tkr", False)):
    parts.append(flerars)
  if k3["equity"]["placement"] == "management_report" and (equity := _equity(writer, registry, ixbrl, k3["equity"], ctx, warnings)):
    parts.append(equity)
  return "\n".join([*parts, *render_resultatdisposition(writer, fb["resultatdisposition"])])


def _declared(writer: FactWriter, context: str) -> str | None:
  return context if writer.has_context(context) else None


def _equity(writer: FactWriter, registry: TaxonomyRegistry, ixbrl: IxbrlArsredovisningInput, equity: K3EquityInput, ctx: Ctx, warnings: list[str]) -> str:
  """The equity specification where the report places it: in the förvaltningsberättelse the year only; as a statement of its own both
  years, the jämförelseår first (as the PDF prints it), its opening at the balance date before the jämförelseår (balans2)."""
  current = render_equity_table(writer, registry, equity["kinds"], equity["posts"], EquityYearContexts(ctx.period0, ctx.balans1, ctx.balans0), warnings)
  if equity["placement"] == "management_report":
    return el("h3", {}, "Förändringar i eget kapital") + current if current else ""
  parts: list[str] = []
  previous_period = ixbrl["previous_period"]
  if equity["previous"] and ctx.period1 and ctx.balans1 and previous_period:
    contexts = EquityYearContexts(ctx.period1, _declared(writer, "balans2"), ctx.balans1)
    if previous := render_equity_table(writer, registry, equity["kinds"], equity["previous"], contexts, warnings):
      parts += [el("h3", {}, escape_text(fmt_range(previous_period))), previous]
  if current:
    parts += [el("h3", {}, escape_text(fmt_range(ixbrl["period"]))), current]
  return "\n".join([el("h2", {}, "Förändring av eget kapital (kr)"), *parts]) if parts else ""


def _cash_flow(
  writer: FactWriter, registry: TaxonomyRegistry, ixbrl: IxbrlArsredovisningInput, cash_flow: K3CashFlowInput, totals: StatementTotals, ctx: Ctx
) -> str:
  """Kassaflödesanalys (indirekt metod), K3 chapter 7 layout, fcf concepts."""
  previous_period = ixbrl["previous_period"]
  rows = [statement_head("Kassaflödesanalys (kr)", fmt_range(ixbrl["period"]), fmt_range(previous_period) if previous_period else "")]

  def cell(row: K3CashFlowRow, amount: Number | None, context: str | None) -> str:
    if amount is None:
      return ""
    concept, fact = row["concept"], None
    if concept and row.get("instant"):
      fact = writer.money(concept, context, amount) if context and writer.has_context(context) else None
    elif concept:
      fact = flow_fact(writer, registry, concept, context, amount)
    return signed_sek(amount) if fact is None else fact

  last_section = None
  for row in cash_flow["rows"]:
    # The result lines repeat RR facts in the same contexts: they carry the RR's figures, so the duplicates are value-identical (TA
    # §2.7.3). Preflight (ACC-K3-KFA-RESULT) refuses a statement whose own figure differs.
    total_key = K3_CASH_FLOW_RESULT_LINES.get(row["concept"] or "")
    result: ConceptAmount | None = getattr(totals, total_key) if total_key else None
    current = result.current if result else row["current"]
    # A statement without a comparative year leaves the column empty, the result line included.
    previous = result.previous if result and row["previous"] is not None else row["previous"]
    if not row["always_show"] and not current and not previous:
      continue
    if row["section"] != last_section:
      if title := _SECTION_TITLES.get(row["section"]):
        rows.append(section_row(title))
      last_section = row["section"]
    match row.get("instant"):
      case "start":
        contexts = (ctx.balans1, _declared(writer, "balans2"))
      case "end":
        contexts = (ctx.balans0, ctx.balans1)
      case _:
        contexts = (ctx.period0, ctx.period1)
    line = row["kind"] == "line"
    cells = [
      el("th", {"scope": "row", "class": "indent" if line else None}, escape_text(row["label"])),
      num_cell(cell(row, current, contexts[0])),
      num_cell(cell(row, previous, contexts[1]) if ctx.period1 else ""),
    ]
    rows.append(el("tr", {"class": None if line else row["kind"]}, "".join(cells)))
  return el("h2", {}, "Kassaflödesanalys") + el("table", {}, "".join(rows))
