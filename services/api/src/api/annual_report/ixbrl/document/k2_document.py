"""The K2 AB årsredovisning as an iXBRL 1.1 XHTML document, entry point risbs (src/lib/bokslut/ixbrl/document/k2-document.ts).

Layout and tagging follow Bolagsverket's official example 1 for K2 and TILLAMPNINGSANVISNING v1.8: vallistor and the räkenskapsår's days
hidden in ix:hidden; the fastställelseintyg wrapped in id="id-innehall-faststallelseintyg" (left out of the kontrollsumma, TA §4.5.3)
with the signing date carrying id="ID_DATUM_UNDERTECKNANDE_FASTSTALLELSEINTYG" (TA §4.4.2); per-signer dates in
UnderskriftArsredovisningForetradareTuple (TA §2.9.1).

What it shares with the K3 document lives in layout.py, sections.py, equity_table.py and statements.py; K2's own is the
förvaltningsberättelse's concepts and the collapsed equity table it falls back to."""

from api.annual_report.ixbrl.document.equity_table import EquityYearContexts, render_equity_table
from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.layout import Ctx, GeneratedIxbrl, assemble_xhtml, num_cell, num_head, register_contexts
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
  K2_BALANSRAKNING_EGET_KAPITAL_SKULDER,
  K2_BALANSRAKNING_TILLGANGAR,
  K2_RESULTATRAKNING,
  render_statements,
)
from api.annual_report.ixbrl.document.xml import el, paragraphs, plain, signed_sek
from api.annual_report.ixbrl.entry_points import get_entry_point
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry, get_concept, get_registry
from api.annual_report.ixbrl.types import IxbrlArsredovisningInput, IxbrlForvaltningsberattelse, read_statements
from api.common.invariants.org_number import format_org_number_display


def generate_k2_ixbrl_document(ixbrl: IxbrlArsredovisningInput) -> GeneratedIxbrl:
  entry_point = get_entry_point(ixbrl["entry_point_id"])
  registry = get_registry(entry_point.registry_id)
  # One spelling of the org number wherever it appears (context identifier, Organisationsnummer fact, page headers, title): NNNNNN-NNNN
  # as in Bolagsverket's examples, whichever format the company settings hold.
  org_number = format_org_number_display(ixbrl["company"]["org_number"])
  writer = FactWriter(entry_point, registry, org_number)
  records = read_statements(ixbrl)
  warnings = list(ixbrl["warnings"])
  ctx = register_contexts(writer, ixbrl)

  # TA §2.22 (status för taggning): the 2024-09-12 K2 AB taxonomy has no tagging-status concept, so nothing is emitted although note
  # bodies beyond Not 1 and medelantal are untagged.
  emit_allman_information(writer, ixbrl, beloppsformat=True)
  pages: list[str | PrintPage] = [
    render_cover_page(writer, ixbrl, org_number),
    _forvaltningsberattelse(writer, registry, ixbrl["forvaltningsberattelse"], ctx, warnings),
    *render_statements(
      writer,
      ixbrl,
      records,
      ctx,
      resultatrakning=K2_RESULTATRAKNING,
      tillgangar=K2_BALANSRAKNING_TILLGANGAR,
      eget_kapital_skulder=K2_BALANSRAKNING_EGET_KAPITAL_SKULDER,
    ),
    *render_notes(writer, registry, ixbrl, records.br, ctx, warnings),
    render_signatures(writer, registry, ixbrl),
  ]
  return {"xhtml": assemble_xhtml(ixbrl, entry_point, writer, pages, org_number), "warnings": warnings}


def _forvaltningsberattelse(writer: FactWriter, registry: TaxonomyRegistry, fb: IxbrlForvaltningsberattelse, ctx: Ctx, warnings: list[str]) -> str:
  parts = [
    el("h2", {}, "Förvaltningsberättelse"),
    el("h3", {}, "Verksamheten"),
    el("h4", {}, "Allmänt om verksamheten"),
    writer.text_html("AllmantVerksamheten", "period0", paragraphs(fb["allmant_om_verksamheten"])),
    el("h4", {}, "Väsentliga händelser under räkenskapsåret"),
    writer.text_html("VasentligaHandelserRakenskapsaret", "period0", paragraphs(fb["vasentliga_handelser"])),
  ]
  # Same statement the PDF prints (ABL 25 kap.); the K2 taxonomy has no concept for it, so it stays untagged text.
  if fb.get("kontrollbalansrakning_upprattad"):
    parts += [
      el("h4", {}, "Kontrollbalansräkning"),
      el("p", {}, "Kontrollbalansräkning har upprättats under räkenskapsåret enligt ABL 25 kap."),
    ]
  if flerars := render_flerarsoversikt(writer, fb["flerarsoversikt"], tkr=fb.get("flerarsoversikt_tkr", False)):
    parts.append(flerars)
  parts.append(_equity(writer, registry, fb, ctx, warnings))
  return "\n".join([*parts, *render_resultatdisposition(writer, fb["resultatdisposition"])])


def _equity(writer: FactWriter, registry: TaxonomyRegistry, fb: IxbrlForvaltningsberattelse, ctx: Ctx, warnings: list[str]) -> str:
  """Förändringar i eget kapital: the report's specification per post and kind of movement, every figure tagged (equity_table.py). The
  collapsed table stays where that one cannot be printed: a version locked before the input carried the specification, a specification
  with nothing in it (a legal form with no equity on the aktiebolag's accounts), and one with a post this document's taxonomy does not
  hold (an ekonomisk förening's insatser)."""
  spec = fb.get("eget_kapital_specifikation")
  if spec and all(get_concept(registry, post["concept"]) for post in spec["posts"]):
    contexts = EquityYearContexts(ctx.period0, ctx.balans1, ctx.balans0)
    if table := render_equity_table(writer, registry, spec["kinds"], spec["posts"], contexts, warnings):
      return table
  return _collapsed_equity(writer, fb, ctx, warnings)


def _collapsed_equity(writer: FactWriter, fb: IxbrlForvaltningsberattelse, ctx: Ctx, warnings: list[str]) -> str:
  equity = fb["eget_kapital"]
  other = equity["ovriga_poster"]
  has_other = other["ib"] != 0 or other["ub"] != 0
  if has_other:
    warnings.append(
      "Eget kapital innehåller poster utöver aktiekapital/balanserat resultat/årets resultat (t.ex. reservfond eller överkursfond). Kolumnen "
      + '"Övriga poster" i förändringstabellen är inte XBRL-taggad: granska innan inlämning.'
    )

  def row(label: str, *, share: str = "", others: str = "", retained: str = "", result: str = "", total: str = "", row_class: str | None = None) -> str:
    cells = [share, *([others] if has_other else []), retained, result, total]
    return el("tr", {"class": row_class}, el("th", {}, label) + "".join(map(num_cell, cells)))

  def fact(name: str, amount: str, *, negated: bool = False, display_minus: bool = False) -> str:
    value = -equity[amount] if negated else equity[amount]
    return writer.money(f"ForandringEgetKapital{name}", ctx.period0, value, display_minus=display_minus)

  def balances(label: str, context: str, side: str, row_class: str | None = None) -> str:
    return row(
      label,
      share=writer.money("Aktiekapital", context, equity["aktiekapital"][side]),
      others=signed_sek(other[side]),
      retained=writer.money("BalanseratResultat", context, equity["balanserat_resultat"][side]),
      result=writer.money("AretsResultatEgetKapital", context, equity["arets_resultat"][side]),
      total=writer.money("EgetKapital", context, equity["totalt"][side]),
      row_class=row_class,
    )

  columns = ["Aktiekapital", *(["Övriga poster"] if has_other else []), "Balanserat resultat", "Årets resultat", "Totalt"]
  rows = [el("tr", {}, el("th", {}, "Förändringar i eget kapital") + "".join(map(num_head, columns)))]
  if ctx.balans1:
    rows.append(balances("Belopp vid årets ingång", ctx.balans1, "ib"))
  if equity["balanseras_i_ny_rakning"] != 0:
    # "Ökning (minskning) av periodens resultat vid balansering i ny räkning": the result column DECREASES by what is carried to
    # balanserat resultat, so its fact is negative (sign="-"). The utdelning concepts below are defined as "Minskning ..." instead and
    # stay positive with a presentational minus.
    rows.append(
      row(
        "Balanseras i ny räkning",
        retained=fact("BalanseratResultatBalanserasNyRakning", "balanseras_i_ny_rakning"),
        result=fact("AretsResultatBalanserasNyRakning", "balanseras_i_ny_rakning", negated=True),
      )
    )
  if equity["utdelning"] != 0:
    rows.append(
      row(
        "Utdelning",
        retained=fact("BalanseratResultatUtdelning", "utdelning", display_minus=True),
        total=fact("TotaltUtdelning", "utdelning", display_minus=True),
      )
    )
  if equity["forandring_aktiekapital"] != 0:
    rows.append(row("Nyemission", share=fact("AktiekapitalNyemission", "forandring_aktiekapital"), total=fact("TotaltNyemission", "forandring_aktiekapital")))
  if (residual := equity["ovrig_forandring_balanserat"]) != 0:
    warnings.append(
      f"Förändringen av balanserat resultat innehåller en post om {plain(residual)} kr som inte kan härledas till utdelning eller "
      + 'balansering: raden "Övrig förändring" är otaggad, granska den.'
    )
    rows.append(row("Övrig förändring", retained=signed_sek(residual), total=signed_sek(residual)))
  if other["ib"] != other["ub"]:
    rows.append(row("Förändring övriga poster", others=signed_sek(other["ub"] - other["ib"])))
  rows += [
    row(
      "Årets resultat",
      result=fact("AretsResultatAretsResultat", "arets_resultat_rorelse"),
      total=fact("TotaltAretsResultat", "arets_resultat_rorelse"),
    ),
    balances("Belopp vid årets utgång", ctx.balans0, "ub", "subtotal"),
  ]
  return el("table", {}, "".join(rows))
