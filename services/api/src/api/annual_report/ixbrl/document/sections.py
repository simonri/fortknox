"""Sections the K2 and K3 iXBRL documents share (src/lib/bokslut/ixbrl/document/sections.ts): the hidden allmän information, the title
page with the fastställelseintyg, the flerårsöversikt, the resultatdisposition, the notes and the signatures. The concepts are the same
in both taxonomies (se-gen-base, se-cd-base and se-bol-base 2021-10-31/2020-12-01); where one is not in a registry, the caller says so
(a missing concept fails generation in the FactWriter)."""

from collections.abc import Callable, Sequence
from decimal import Decimal

from api.annual_report.ixbrl.certificate_role import certificate_role
from api.annual_report.ixbrl.document.depreciation_principles import render_depreciation_principles
from api.annual_report.ixbrl.document.fixed_asset_note import render_fixed_asset_tables
from api.annual_report.ixbrl.document.ix import FactWriter, TupleRef
from api.annual_report.ixbrl.document.layout import Ctx, num_cell, num_head, period_column_label, unbroken
from api.annual_report.ixbrl.document.print_model import PrintBlock, PrintPage, paginate, print_block
from api.annual_report.ixbrl.document.revisorspateckning_section import render_revisorspateckning
from api.annual_report.ixbrl.document.xml import el, escape_text, format_sek_abs, paragraph_list, paragraphs, plain
from api.annual_report.ixbrl.k2_mapper import ConceptAmounts
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry, get_concept
from api.annual_report.ixbrl.types import FlerarsRow, IxbrlArsredovisningInput, IxbrlFaststallelseintyg, IxbrlNote, IxbrlShareCapital, Resultatdisposition
from api.common.format import intl_decimal
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import Number, round_ore, to_double

_AMOUNTS_SENTENCE = "Om inte annat särskilt anges, redovisas alla belopp i hela kronor (sek)."


def emit_allman_information(writer: FactWriter, ixbrl: IxbrlArsredovisningInput, *, beloppsformat: bool) -> None:
  """Hidden allmän-information facts (TA §2.15, §3.9.3): språk, land, valuta, the beloppsformat vallista where the taxonomy has it (K2; K3
  dropped BeloppsformatList), who presents the report, and the räkenskapsår's days."""
  presented_by = "StyrelsenVerkstallandeDirektoren" if ixbrl["underskrifter"]["har_vd"] else "Styrelsen"
  choices = {
    "SprakHandlingUpprattadList": "SprakSvenskaMember",
    "LandForetagetsSateList": "LandSverigeMember",
    "RedovisningsvalutaHandlingList": "ValutaSvenskaKronorMember",
    **({"BeloppsformatList": "BeloppsformatNormalformMember"} if beloppsformat else {}),
    "FinansiellRapportList": f"FinansiellRapport{presented_by}AvgerArsredovisningMember",
  }
  for concept, member in choices.items():
    writer.hidden_enum(concept, "period0", f"se-mem-base:{member}")
  writer.hidden_date("RakenskapsarForstaDag", "period0", ixbrl["period"]["start"])
  writer.hidden_date("RakenskapsarSistaDag", "period0", ixbrl["period"]["end"])


def _disposition_decision(writer: FactWriter, intyg: IxbrlFaststallelseintyg, summa: Number) -> str:
  """The decision sentences are enumerations in the schema: the stämma decides on a "vinstdisposition" when the free equity at its
  disposal is positive and on the "behandling av ansamlad förlust" when it is negative."""
  subject = "behandling av ansamlad förlust" if to_double(summa) < 0 else "vinstdisposition"
  match intyg["resultatdisposition_outcome"]:
    case "proposal_approved":
      return writer.text_plain(
        "ArsstammaResultatDispositionGodkannaStyrelsensForslag", "balans0", f"Årsstämman beslöt att godkänna styrelsens förslag till {subject}."
      )
    case "alternative_decision":
      decision = intyg["resultatdisposition_decision"]
      return "<br/>".join(
        [
          writer.text_plain(
            "ArsstammaResultatDispositionInteGodkannaStyrelsensForslag",
            "balans0",
            f"Årsstämman beslöt att inte godkänna styrelsens förslag till {subject}.",
          ),
          writer.text_plain("ArsstammaResultatDispositionBeslutstext", "balans0", "[årsstämmans beslut saknas]" if decision is None else decision),
        ]
      )
    case _:
      return "[årsstämmans beslut om resultatdisposition saknas]"


def _faststallelseintyg(writer: FactWriter, ixbrl: IxbrlArsredovisningInput) -> str:
  intyg = ixbrl["faststallelseintyg"]
  # A missing AGM date renders as a visible placeholder: never today's date. Preflight 1103 blocks the submission path until the date
  # exists.
  agm_date = intyg["arsstamma_datum"]
  arsstamma = "[datum för årsstämma saknas]" if agm_date is None else unbroken(writer.date("Arsstamma", "balans0", agm_date))
  decision = _disposition_decision(writer, intyg, ixbrl["forvaltningsberattelse"]["resultatdisposition"]["summa"])
  adopted = writer.text_plain(
    "FaststallelseResultatBalansrakning", "balans0", "Jag intygar att resultaträkningen och balansräkningen har fastställts på årsstämma"
  )
  original = writer.text_plain(
    "IntygandeOriginalInnehall",
    "balans0",
    "Jag intygar att innehållet i dessa elektroniska handlingar överensstämmer med originalen och att originalen undertecknats av samtliga "
    + "personer som enligt lag ska underteckna dessa.",
  )
  signed_by = [
    f"<strong>{writer.text_plain('UnderskriftFaststallelseintygElektroniskt', 'balans0', 'Elektroniskt underskriven av')}:</strong><br/>",
    writer.text_plain("UnderskriftFaststallelseintygForetradareTilltalsnamn", "period0", intyg["signer_first_name"]),
    " ",
    writer.text_plain("UnderskriftFaststallelseintygForetradareEfternamn", "period0", intyg["signer_last_name"]),
    ", ",
    writer.text_plain("UnderskriftFaststallelseintygForetradareForetradarroll", "period0", certificate_role(intyg["signer_role"])),
    "<br/>",
    writer.date("UnderskriftFastallelseintygDatum", "balans0", intyg["genererat_datum"], fact_id="ID_DATUM_UNDERTECKNANDE_FASTSTALLELSEINTYG"),
  ]
  # The spaces before the <br/> and inside ix:continuation keep the sentences apart in the XBRL value, which drops the markup (the
  # official example reads "... 2017-03-21. Årsstämman beslöt ...").
  attested = writer.text_html("ArsstammaIntygande", "balans0", f"{adopted} {arsstamma}. <br/>{decision}", continued_at="intygande_forts")
  return el(
    "div",
    {"class": "ar-cert", "id": "id-innehall-faststallelseintyg"},
    "\n".join(
      [
        el("h3", {}, "Fastställelseintyg"),
        el("p", {}, attested),
        el("p", {}, el("ix:continuation", {"id": "intygande_forts"}, f" {original}")),
        el("p", {}, "".join(signed_by)),
      ]
    ),
  )


def render_cover_page(writer: FactWriter, ixbrl: IxbrlArsredovisningInput, org_number: str, *, mat_enhet: bool = False) -> str:
  """Title page: company identity, the report's title and the fastställelseintyg. `mat_enhet` tags the amounts sentence with
  se-cd-base:MatEnhet, the K3 allmän-information concept for the unit amounts are stated in (official K3 example 3, 2021); K2 has no
  such concept and leaves it untagged."""
  company, period = ixbrl["company"], ixbrl["period"]
  # Säte as on the PDF's cover ("Säte: X"), tagged: all of Allmän information MUST be tagged (TA §2.9.2).
  sate = js_trim(company["registered_office"] or "")
  identity = [
    writer.text_plain("ForetagetsNamn", "period0", company["name"]),
    "<br/><abbr>Org.nr</abbr> ",
    writer.text_plain("Organisationsnummer", "period0", org_number),
    "<br/>Säte: " + writer.text_plain("ForetagetsSate", "period0", sate) if sate else "",
  ]
  start, end = (unbroken(escape_text(day)) for day in (period["start"], period["end"]))
  presented_by = "Styrelsen och verkställande direktören" if ixbrl["underskrifter"]["har_vd"] else "Styrelsen"
  return "\n".join(
    [
      el("p", {}, "".join(identity)),
      el("h1", {}, f"Årsredovisning för räkenskapsåret {start} till {end}"),
      el("p", {}, f"{presented_by} avger följande årsredovisning."),
      # Comparatives sit in their own column, never in parentheses, so the example's "Uppgifter inom parentes avser föregående år" would
      # describe a layout this document does not have.
      el("p", {}, writer.text_plain("MatEnhet", "period0", _AMOUNTS_SENTENCE) if mat_enhet else _AMOUNTS_SENTENCE),
      _faststallelseintyg(writer, ixbrl),
    ]
  )


def render_flerarsoversikt(writer: FactWriter, rows: Sequence[FlerarsRow], *, tkr: bool = False) -> str:
  """Flerårsöversikt: column per year. Whole kronor by default, which keeps the facts it repeats from the resultaträkning identical to
  them. With `tkr` (the year's choice) nettoomsättning and resultat efter finansiella poster are stated in thousands of kronor at scale 3
  (TA §2.10.3), as in Bolagsverket's K2 example 1: the same concept may appear at another scale when the values correspond (TA §2.7.3),
  and a tkr figure rounded from the whole-krona one always does. The unit is said in the table's heading, as for kronor; the rows keep
  the taxonomy's own labels (TA §2.20). Soliditet is a percentage either way. Empty when there are no rows."""
  if not rows:
    return ""
  amount = writer.money_thousands if tkr else writer.money

  def soliditet(context: str, row: FlerarsRow) -> str:
    return "" if row["soliditet_pct"] is None else writer.percent("Soliditet", context, row["soliditet_pct"])

  def row_for(label: str, kind: str, emit: Callable[[str, FlerarsRow], str]) -> str:
    contexts = [f"{kind}{index}" for index in range(len(rows))]
    cells = [emit(context, row) if writer.has_context(context) else "" for context, row in zip(contexts, rows, strict=True)]
    return el("tr", {}, el("th", {}, label) + "".join(num_cell(cell) for cell in cells))

  header = el("th", {}, f"Flerårsöversikt ({'tkr' if tkr else 'kr'})") + "".join(num_head(escape_text(row["year"])) for row in rows)
  return el(
    "table",
    {},
    el("tr", {}, header)
    + row_for("Nettoomsättning", "period", lambda context, row: amount("Nettoomsattning", context, row["nettoomsattning"]))
    + row_for(
      "Resultat efter finansiella poster",
      "period",
      lambda context, row: amount("ResultatEfterFinansiellaPoster", context, row["resultat_efter_finansiella_poster"]),
    )
    + row_for("Soliditet (%)", "balans", soliditet),
  )


def render_resultatdisposition(writer: FactWriter, disposition: Resultatdisposition) -> list[str]:
  """BalanseratResultat/AretsResultatEgetKapital/Overkursfond are repeated from the BR in the same balans0 context, so the values MUST be
  identical (TA §2.7.3): fri överkursfond gets its own row tagged with its own concept instead of being folded into balanserat
  resultat."""

  def heading(label: str) -> str:
    return el("tr", {}, el("th", {}, label) + num_head())

  def row(label: str, concept: str, amount: Number, row_class: str | None = None) -> str:
    return el("tr", {"class": row_class}, el("th", {}, label) + num_cell(writer.money(concept, "balans0", amount)))

  rows = [heading("Till årsstämmans förfogande står följande medel (kr)")]
  if disposition["overkursfond"] != 0:
    rows.append(row("Överkursfond", "Overkursfond", disposition["overkursfond"]))
  rows += [
    row("Balanserat resultat", "BalanseratResultat", disposition["balanserat_resultat"]),
    row("Årets resultat", "AretsResultatEgetKapital", disposition["arets_resultat"]),
    row("Summa", "FrittEgetKapital", disposition["summa"], "subtotal"),
    heading("Styrelsen föreslår att medlen disponeras så att"),
  ]
  if disposition["utdelning"] != 0:
    rows.append(row("till aktieägarna utdelas", "ForslagDispositionUtdelning", disposition["utdelning"]))
  rows += [
    row("i ny räkning balanseras", "ForslagDispositionBalanserasINyRakning", disposition["balanseras_i_ny_rakning"]),
    row("Summa", "ForslagDisposition", disposition["summa"], "subtotal"),
  ]
  parts = [el("h3", {}, "Resultatdisposition"), el("table", {}, "".join(rows))]
  comment = disposition["kommentar"]
  if comment and js_trim(comment):
    parts.append(writer.text_html("DispositionerVinstForlustKommentar", "balans0", paragraphs(comment)))
  return parts


_PRINCIPLES = js_re("redovisnings.*principer", "i")
_MEDELANTAL = js_re("medelantal.*anst", "i")
_LONG_TERM_DEBT = js_re("långfristiga skulder", "i")
_SECURITIES = js_re("ställda säkerheter", "i")
_CONTINGENCIES = js_re("eventualförpliktelser", "i")
_PARENT_COMPANY = js_re("koncernförhållanden", "i")
_MANAGEMENT_LOANS = js_re("^lån till ledande befattningshavare$", "i")
_AKTIEKAPITAL = js_re("^aktiekapital$", "i")
_MANAGEMENT_LOANS_CONCEPT = "NotLanSakerheterAtagandenFormanLedandeBefattningshavare"


def _share_capital_note(writer: FactWriter, share_capital: IxbrlShareCapital, br: ConceptAmounts, warnings: list[str]) -> str:
  """Same sentence as the PDF note (report_notes.py), with the registered amount tagged: it repeats the BR fact Aktiekapital@balans0, and
  repeated data MUST be tagged everywhere it appears (TA §2.7.2) with an identical value (TA §2.7.3). When the books disagree with the
  registered amount the note stays untagged and the user is told."""
  registered, shares = to_double(share_capital["aktiekapital"]), to_double(share_capital["antal_aktier"])
  booked = br["Aktiekapital"].current if "Aktiekapital" in br else None
  if booked is not None and to_double(booked) == registered:
    amount = writer.money("Aktiekapital", "balans0", registered)
  else:
    amount = format_sek_abs(registered)
    warnings.append(
      f"Aktiekapitalet i noten ({plain(registered)} kr) skiljer sig från aktiekapitalet i balansräkningen ({plain(booked or Decimal(0))} kr): "
      + "stäm av konto 2081 mot registrerat aktiekapital innan inlämning."
    )
  kvotvarde = intl_decimal(round_ore(registered / shares))
  return el("p", {}, f"Aktiekapital: {amount} kr. Antal aktier: {intl_decimal(shares)}. Kvotvärde per aktie: {kvotvarde} kr.")


def _medelantal_table(writer: FactWriter, ixbrl: IxbrlArsredovisningInput, ctx: Ctx) -> str:
  """The FTE figure as tagged facts (TA §2.14) for both years."""
  medelantal, previous_period = ixbrl["medelantal_anstallda"], ixbrl["previous_period"]
  concept, previous = "MedelantaletAnstallda", medelantal["previous"]
  head = num_head(escape_text(period_column_label(ixbrl["period"]))) + num_head(escape_text(period_column_label(previous_period)) if previous_period else "")
  figures = [
    writer.antal_anstallda(concept, "period0", medelantal["current"]),
    writer.antal_anstallda(concept, ctx.period1, previous) if ctx.period1 and previous is not None else "",
  ]
  return el("table", {}, el("tr", {}, el("th", {}, "") + head) + el("tr", {}, el("th", {}, "Medelantal anställda") + "".join(map(num_cell, figures))))


def _note_parts(
  writer: FactWriter, registry: TaxonomyRegistry, ixbrl: IxbrlArsredovisningInput, br: ConceptAmounts, ctx: Ctx, warnings: list[str], note: IxbrlNote
) -> list[str]:
  """The pieces of a note's body, each printed on one sheet."""
  title, body, disclosures = note["title"], note["body"], ixbrl["disclosures"]
  parent_company, share_capital = disclosures["parent_company"], disclosures.get("aktiekapital_not")

  def has(concept: str) -> bool:
    return get_concept(registry, concept) is not None

  if fixed_assets := note.get("fixed_assets"):
    return render_fixed_asset_tables(writer, registry, ixbrl["period"], br, fixed_assets, warnings)
  if principles := note.get("depreciation_principles"):
    return render_depreciation_principles(writer, registry, body, principles)
  if share_capital and _AKTIEKAPITAL.search(js_trim(title)):
    return [_share_capital_note(writer, share_capital, br, warnings)]
  if _PRINCIPLES.search(title) and has("RedovisningsVarderingsprinciper"):
    return [writer.text_html("RedovisningsVarderingsprinciper", "period0", paragraphs(body))]
  if _MEDELANTAL.search(title):
    return [_medelantal_table(writer, ixbrl, ctx)]
  if _LONG_TERM_DEBT.search(title) and has("LangfristigaSkulderForfallerSenare5Ar"):
    # The tagged amount stays with the last paragraph of the note's text.
    amount = writer.money("LangfristigaSkulderForfallerSenare5Ar", "balans0", disclosures["long_term_debt_over_five_years"])
    fact = el("p", {"class": "note-fact"}, f"Belopp som förfaller senare än fem år efter balansdagen: {amount} kr.")
    *text, last = paragraph_list(body) or [""]
    return [*text, last + fact]
  if _SECURITIES.search(title) and has("NotStalldaSakerheter"):
    return [writer.text_plain("NotStalldaSakerheter", "balans0", disclosures["securities_pledged"])]
  if _CONTINGENCIES.search(title) and has("NotEventualforpliktelser"):
    return [writer.text_plain("NotEventualforpliktelser", "balans0", disclosures["contingent_liabilities"])]
  if parent_company and _PARENT_COMPANY.search(title) and has("NotUpplysningModerforetag"):
    return [writer.text_plain("NotUpplysningModerforetag", "period0", parent_company)]
  if _MANAGEMENT_LOANS.search(js_trim(title)) and has(_MANAGEMENT_LOANS_CONCEPT):
    # ÅRL 5 kap. 18 §: the note is the company's own text, one fact that keeps its paragraphs.
    return [writer.text_html(_MANAGEMENT_LOANS_CONCEPT, "period0", paragraphs(body))]
  return paragraph_list(body)


def render_notes(
  writer: FactWriter, registry: TaxonomyRegistry, ixbrl: IxbrlArsredovisningInput, br: ConceptAmounts, ctx: Ctx, warnings: list[str]
) -> list[PrintPage]:
  """Only the facts the taxonomy defines are tagged (principles, medelantal anställda, the ÅRL 5 kap. disclosures, aktiekapital, the K2
  anläggningstillgångar tables); every other note body is rendered untagged. A concept the registry does not hold leaves its note
  untagged instead of failing the document.

  The notes are as long as the company makes them, so they are divided into pages that each fit a sheet (print_model.py). A note's
  heading stays with the first piece of its body, and the section's heading with the first note; a note is divided only between pieces
  that stand on their own: the tables of two balance sheet posts, two paragraphs of an untagged text. A tagged text is one fact and one
  piece, however long."""
  section_heading = el("h2", {}, "Noter")
  if not ixbrl["noter"]:
    return paginate([print_block(section_heading)])
  blocks: list[PrintBlock] = []
  for note in ixbrl["noter"]:
    heading = el("h3", {"id": f"not-{note['number']}"}, f"Not {note['number']} {escape_text(note['title'])}")
    first, *rest = _note_parts(writer, registry, ixbrl, br, ctx, warnings, note) or [""]
    above = "" if blocks else f"{section_heading}\n"
    blocks += [print_block(f"{above}{heading}\n{first}"), *map(print_block, rest)]
  return paginate(blocks)


_SIGNER_TUPLE = "UnderskriftArsredovisningForetradareTuple"


def render_signatures(writer: FactWriter, registry: TaxonomyRegistry, ixbrl: IxbrlArsredovisningInput) -> str:
  """Underskrifter: ort and datering, one UnderskriftArsredovisningForetradareTuple per board signer with their own date (TA §2.9.1), then
  the revisor's påteckning."""
  signatures = ixbrl["underskrifter"]
  ort, dated = signatures["ort"], signatures["dateringsdatum"]
  place = writer.text_plain("UndertecknandeArsredovisningOrt", "period0", ort) if get_concept(registry, "UndertecknandeArsredovisningOrt") else escape_text(ort)
  # Datering av årsredovisning is reinstated for fiscal years beginning 2024-07-01 or later (element-list note on
  # UndertecknandeArsredovisningDatum); TA §2.9.3 forbade it for earlier years.
  if dated and ixbrl["period"]["start"] >= "2024-07-01":
    place += " den " + writer.date("UndertecknandeArsredovisningDatum", "period0", dated)

  declarations: list[str] = []
  signers: list[str] = []
  for signer in signatures["signers"]:
    tuple_id = writer.declare_tuple_id(_SIGNER_TUPLE)
    declarations.append(writer.tuple_declaration(_SIGNER_TUPLE, tuple_id))

    def in_tuple(name: str, tuple_id: str = tuple_id) -> TupleRef:
      return TupleRef(tuple_id, registry.tuples[_SIGNER_TUPLE].order_of(name))

    def member(name: str, value: str, in_tuple: Callable[[str], TupleRef] = in_tuple) -> str:
      return writer.text_plain(name, "period0", value, in_tuple=in_tuple(name))

    inner = [
      el("span", {"class": "sig"}, escape_text(js_trim(f"{signer['first_name']} {signer['last_name']}"))),
      "<br/>",
      member("UnderskriftHandlingTilltalsnamn", signer["first_name"]),
      " ",
      member("UnderskriftHandlingEfternamn", signer["last_name"]),
    ]
    if signer["role"]:
      inner += ["<br/>", member("UnderskriftHandlingRoll", signer["role"])]
    # Per-signer date: mandatory for FY ending 2021-12-31+ (TA §2.9.1, kontrollera 1107/1214). An unsigned request has none: the fact is
    # omitted (never fabricated) and preflight 1214 blocks filing.
    if signer["signed_date"] is not None:
      inner += ["<br/>", writer.date("UndertecknandeDatum", "period0", signer["signed_date"], in_tuple=in_tuple("UndertecknandeDatum"))]
    signers.append(el("div", {"class": "ar-sign-name"}, "".join(inner)))
  parts = [el("h2", {}, "Underskrifter"), el("p", {}, place), "\n".join(declarations), "\n".join(signers)]
  # The revisor's hänvisning to the revisionsberättelse (ABL 9 kap. 28 §).
  if pateckning := render_revisorspateckning(writer, registry, ixbrl.get("revisorspateckning"), "period0"):
    parts.append(pateckning)
  return "\n".join(parts)
