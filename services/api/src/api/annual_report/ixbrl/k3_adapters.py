"""The seams between the K3 iXBRL document and the K3 data the report carries (src/lib/bokslut/ixbrl/k3-adapters.ts), one per seam:

1. K3 balance sheet posts: a mapping in K3 presentation has K3's own posts carved out; a plain K2 mapping keeps them folded into their
   K2 posts (k3_balance_sheet_source says which). Either way the K2 names K3 does not use are renamed (k3_concept_amounts).
2. The equity specification: per post and movement kind from the ledger. Without one, k3_equity_input derives the movements from closing
   balances and marks the input `closing_balances`, which preflight refuses to file (ACC-K3-EQUITY-SOURCE).
3. The kassaflödesanalys: a K3 chapter 7 statement keyed by line. Without one, k3_cash_flow_input maps the older summary report and marks
   it `summary`, which preflight refuses to file (ACC-K3-KFA-SOURCE).
4. The förvaltningsberättelse items: K3 3.7 c-g and the other texts K3 asks for, by fdr concept."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

from api.annual_report.equity_kinds import equity_movement_label
from api.annual_report.ixbrl.document.xml import whole
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, ConceptAmounts, K2MappingResult, TotalKey
from api.annual_report.ixbrl.types import (
  BalanceSheetSource,
  K3CashFlowInput,
  K3CashFlowRow,
  K3CashFlowSection,
  K3EquityInput,
  K3EquityPost,
  K3ForvaltningsberattelseText,
)
from api.money import Number, round_ore, to_double
from api.reports.kassaflodesanalys_layout import KASSAFLODESANALYS_LAYOUT

type Framework = Literal["k2", "k3"]

_ZERO = Decimal(0)

# K2 names that K3 does not use (se-gen-base 2021-10-31), per statement.
K3_RR_RENAMES = {"OvrigaBokslutsdispositioner": "AndraBokslutsdispositioner"}
K3_BR_RENAMES = {
  "OvrigaObeskattadeReserver": "AndraObeskattadeReserver",
  "ForskottImmateriellaAnlaggningstillgangar": "PagaendeUtvecklingsarbetenForskottImmateriellaAnlaggningstillgangar",
}


def _add_amounts(a: ConceptAmount | None, b: ConceptAmount) -> ConceptAmount:
  if a is None:
    return b
  previous = None if a.previous is None and b.previous is None else (a.previous or _ZERO) + (b.previous or _ZERO)
  return ConceptAmount(a.current + b.current, previous)


def _renamed(amounts: ConceptAmounts, renames: Mapping[str, str]) -> ConceptAmounts:
  out: ConceptAmounts = {}
  for concept, amount in amounts.items():
    target = renames.get(concept, concept)
    out[target] = _add_amounts(out.get(target), amount)
  return out


def k3_concept_amounts(rr: ConceptAmounts, br: ConceptAmounts) -> tuple[ConceptAmounts, ConceptAmounts]:
  """The RR and BR amounts under K3's own concept names."""
  return _renamed(rr, K3_RR_RENAMES), _renamed(br, K3_BR_RENAMES)


def k3_balance_sheet_source(mapping: K2MappingResult) -> BalanceSheetSource:
  return "k3_presentation" if mapping.presentation == "k3" else "k2_mapping"


# Equity specification

# The equity posts of the K3 balance sheet, in ÅRL bilaga 1 order: (concept, label, bound).
K3_EQUITY_POSTS = (
  ("Aktiekapital", "Aktiekapital", True),
  ("EjRegistreratAktiekapital", "Ej registrerat aktiekapital", True),
  ("OverkursfondBunden", "Bunden överkursfond", True),
  ("Uppskrivningsfond", "Uppskrivningsfond", True),
  ("Reservfond", "Reservfond", True),
  ("FondUtvecklingsutgifter", "Fond för utvecklingsutgifter", True),
  ("Overkursfond", "Fri överkursfond", False),
  ("FondVerkligtVarde", "Fond för verkligt värde", False),
  ("BalanseratResultat", "Balanserat resultat", False),
  ("AretsResultatEgetKapital", "Årets resultat", False),
)
_CLOSING_BALANCE_KINDS = ("resultatdisposition", "utdelning", "nyemission", "ovrigt", "arets_resultat")


def _is_equity_specification(spec: Any) -> bool:
  if not isinstance(spec, Mapping) or not isinstance(spec.get("kinds"), list | tuple):
    return False
  current = spec.get("current")
  return isinstance(current, Mapping) and isinstance(current.get("posts"), list | tuple)


def _whole(amount: Number) -> Decimal:
  """Whole kronor of an amount with öre, as every other figure of the document."""
  return Decimal(whole(round_ore(to_double(amount))))


def _specification_posts(year: Mapping[str, Any], br: ConceptAmounts, column: Literal["current", "previous"]) -> list[K3EquityPost]:
  posts: list[K3EquityPost] = []
  for post in year["posts"]:
    # The balance sheet's own closing figure: the specification ties to it, and the document repeats the BR fact.
    booked = getattr(br[post["concept"]], column) if post["concept"] in br else None
    posts.append(
      {
        "concept": post["concept"],
        "label": post["label"],
        "bound": post["bound"],
        "opening": _whole(post["opening"]),
        "closing": _whole(post["closing"]) if booked is None else booked,
        "movements": {kind: _whole(amount) for kind, amount in post["movements"].items() if amount is not None},
      }
    )
  return posts


def k3_equity_from_specification(spec: Mapping[str, Any], br: ConceptAmounts, framework: Framework = "k3") -> K3EquityInput:
  """The row labels are the ones the report prints for the year's regelverk, so the PDF and the iXBRL document cannot name a row
  differently."""
  previous = spec.get("previous")
  return {
    "source": "ledger",
    "kinds": [{"kind": kind, "label": equity_movement_label(kind, framework)} for kind in spec["kinds"]],
    "posts": _specification_posts(spec["current"], br, "current"),
    "placement": "separate_statement" if spec.get("placement") == "separate_statement" else "management_report",
    "previous": _specification_posts(previous, br, "previous") if previous else None,
  }


def k3_equity_from_closing_balances(br: ConceptAmounts, framework: Framework = "k3") -> K3EquityInput:
  """Movements read off the balances: last year's result is carried forward (resultatdisposition), a fall in balanserat resultat beyond
  it is shown as utdelning, a change of aktiekapital as nyemission, anything else as övriga förändringar. A reading of balances, not of
  the year's verifikat, so preflight refuses to file it."""
  nothing = ConceptAmount(_ZERO, None)
  carried = br.get("AretsResultatEgetKapital", nothing).previous or _ZERO
  posts: list[K3EquityPost] = []
  for concept, label, bound in K3_EQUITY_POSTS:
    amount = br.get(concept, nothing)
    opening, closing = amount.previous or _ZERO, amount.current
    if opening == 0 and closing == 0:
      continue
    match concept:
      case "AretsResultatEgetKapital":
        movements = ({"resultatdisposition": -carried} if carried else {}) | {"arets_resultat": closing}
      case "BalanseratResultat":
        residual = closing - (opening + carried)
        movements = {"resultatdisposition": carried, "utdelning" if residual < 0 else "ovrigt": residual}
        movements = {kind: each for kind, each in movements.items() if each}
      case _:
        movements = {"nyemission" if concept == "Aktiekapital" else "ovrigt": closing - opening} if closing != opening else {}
    posts.append({"concept": concept, "label": label, "bound": bound, "opening": opening, "closing": closing, "movements": dict(movements)})
  return {
    "source": "closing_balances",
    "kinds": [{"kind": kind, "label": equity_movement_label(kind, framework)} for kind in _CLOSING_BALANCE_KINDS],
    "posts": posts,
    "placement": "management_report",
    "previous": None,
  }


def k3_equity_input(report: Mapping[str, Any] | None, br: ConceptAmounts, framework: Framework = "k3") -> K3EquityInput:
  """The equity input for a report: its specification when it has one, else the closing balances. The K2 document reads the same input,
  with the K2 row labels."""
  spec = report.get("equity_specification") if report else None
  if spec is None or not _is_equity_specification(spec):
    return k3_equity_from_closing_balances(br, framework)
  return k3_equity_from_specification(spec, br, framework)


# Kassaflödesanalys

# Cash flow lines that repeat an RR total (the statement starts from rörelseresultat in chapter 7, from resultat efter finansiella poster
# in the summary), by concept: the K3 document tags them with the RR's figure.
K3_CASH_FLOW_RESULT_LINES: dict[str, TotalKey] = {
  "Rorelseresultat": "rorelseresultat",
  "ResultatEfterFinansiellaPoster": "resultat_efter_finansiella_poster",
  "AretsResultat": "arets_resultat",
}
# Likvida medel is an instant concept, read at the year's start for _ib and at its end for _ub.
_INSTANTS: dict[str, Literal["start", "end"]] = {"likvida_medel_ib": "start", "likvida_medel_ub": "end"}


def _cash_flow_row(
  key: str,
  section: K3CashFlowSection,
  label: str,
  concept: str | None,
  current: Number,
  *,
  previous: Number | None = None,
  kind: Literal["line", "subtotal", "total"] = "line",
  always_show: bool = False,
) -> K3CashFlowRow:
  row: K3CashFlowRow = {
    "key": key,
    "section": section,
    "label": label,
    "concept": concept,
    "kind": kind,
    "current": _whole(current),
    "previous": None if previous is None else _whole(previous),
    "always_show": always_show,
  }
  if key in _INSTANTS:
    row["instant"] = _INSTANTS[key]
  return row


def k3_cash_flow_from_statement(statement: Mapping[str, Any]) -> K3CashFlowInput:
  """A K3 chapter 7 statement. Its rows are the kassaflödesanalys layout itself, so the iXBRL and the report cannot drift."""
  current, previous = statement["current"], statement["previous"]
  return {
    "source": "chapter7",
    "rows": [
      _cash_flow_row(
        row.key,
        row.section,
        row.label,
        row.concept,
        current["amounts"].get(row.key, _ZERO),
        previous=previous["amounts"].get(row.key, _ZERO) if previous else None,
        kind=row.kind,
        always_show=row.always_show,
      )
      for row in KASSAFLODESANALYS_LAYOUT
    ],
    "reconciled": all(year["reconciliation"]["is_reconciled"] for year in (current, previous) if year),
  }


def k3_cash_flow_from_summary(summary: Mapping[str, Any]) -> K3CashFlowInput:
  """The summary report, one year, net investing and financing flows. Only lines with a matching taxonomy concept are tagged; net
  acquisitions/disposals and net borrowing stay untagged (K3 7.11 asks for them gross). Preflight refuses to file it."""

  def flows(part: str, *keys: str) -> Decimal:
    return sum((round_ore(to_double(summary[part].get(key) or 0)) for key in keys), _ZERO)

  def lopande(*keys: str) -> Decimal:
    return flows("lopande", *keys)

  def investering(key: str) -> Decimal:
    return flows("investerings", key)

  def finansiering(key: str) -> Decimal:
    return flows("finansierings", key)

  adjustments = ("avskrivningar", "ovriga_ej_kassaflodesposter")
  before_working_capital = ("resultat_efter_finansiella_poster", *adjustments, "skatt_betald", "koncernbidrag")
  liquid = summary["reconciliation"]
  row = _cash_flow_row
  return {
    "source": "summary",
    "rows": [
      row(
        "resultat_efter_finansiella_poster",
        "lopande",
        "Resultat efter finansiella poster",
        "ResultatEfterFinansiellaPoster",
        lopande("resultat_efter_finansiella_poster"),
        always_show=True,
      ),
      row(
        "justeringar_ej_kassaflode",
        "lopande",
        "Justeringar för poster som inte ingår i kassaflödet",
        "JusteringPosterSomInteIngarIKassaflodet",
        lopande(*adjustments),
        always_show=True,
      ),
      row("betald_inkomstskatt", "lopande", "Betald inkomstskatt", "BetaldSkatt", lopande("skatt_betald"), always_show=True),
      row("koncernbidrag", "lopande", "Erhållna och lämnade koncernbidrag", None, lopande("koncernbidrag")),
      row(
        "kassaflode_fore_rorelsekapital",
        "lopande",
        "Kassaflöde från den löpande verksamheten före förändringar av rörelsekapital",
        "KassaflodeLopandeVerksamhetenForeForandringarRorelsekapital",
        lopande(*before_working_capital),
        kind="subtotal",
        always_show=True,
      ),
      row(
        "forandring_varulager",
        "lopande",
        "Förändring av varulager",
        "ForandringKassaflodeVarulagerPagaendeArbeten",
        lopande("delta_varulager"),
      ),
      row(
        "forandring_rorelsefordringar",
        "lopande",
        "Förändring av rörelsefordringar",
        "ForandringKassaflodeRorelsefodringar",
        lopande("delta_kortfristiga_fordringar"),
        always_show=True,
      ),
      row(
        "forandring_rorelseskulder",
        "lopande",
        "Förändring av rörelseskulder",
        "ForandringKassaflodeRorelseskulder",
        lopande("delta_kortfristiga_skulder"),
        always_show=True,
      ),
      row("ovriga_poster", "lopande", "Övriga poster", None, lopande("ovriga_poster")),
      row(
        "kassaflode_lopande",
        "lopande",
        "Kassaflöde från den löpande verksamheten",
        "KassaflodeLopandeVerksamheten",
        lopande("total"),
        kind="total",
        always_show=True,
      ),
      row("forvarv_anlaggningar", "investering", "Förvärv av anläggningstillgångar", None, investering("forvarv_anlaggningar")),
      row("avyttring_anlaggningar", "investering", "Avyttring av anläggningstillgångar", None, investering("avyttring_anlaggningar")),
      row(
        "forandring_kortfristiga_placeringar",
        "investering",
        "Förändring av kortfristiga placeringar",
        "ForandringKassaflodeOvrigaKortfristigaPlaceringar",
        investering("kortfristiga_placeringar"),
      ),
      row(
        "kassaflode_investering",
        "investering",
        "Kassaflöde från investeringsverksamheten",
        "KassaflodeInvesteringsverksamheten",
        investering("total"),
        kind="total",
        always_show=True,
      ),
      row("forandring_lan", "finansiering", "Förändring av lån", None, finansiering("delta_lan")),
      row("nyemission", "finansiering", "Nyemission", "NyemissionKassaflode", finansiering("nyemission")),
      row(
        "erhallna_aktieagartillskott",
        "finansiering",
        "Erhållna aktieägartillskott",
        "ErhallnaAktieagartillskottKassaflode",
        finansiering("erhallna_aktieagartillskott"),
      ),
      row("utbetald_utdelning", "finansiering", "Utbetald utdelning", "UtbetaldUtdelningKassaflode", finansiering("utdelningar")),
      row(
        "kassaflode_finansiering",
        "finansiering",
        "Kassaflöde från finansieringsverksamheten",
        "KassaflodeFinansieringsverksamheten",
        finansiering("total"),
        kind="total",
        always_show=True,
      ),
      row("arets_kassaflode", "likvida_medel", "Årets kassaflöde", "AretsKassaflode", summary["total_cash_flow"], kind="total", always_show=True),
      row("likvida_medel_ib", "likvida_medel", "Likvida medel vid årets början", "LikvidaMedel", liquid["opening_cash_1xxx"], always_show=True),
      row(
        "likvida_medel_ub",
        "likvida_medel",
        "Likvida medel vid årets slut",
        "LikvidaMedel",
        liquid["closing_cash_1xxx"],
        kind="total",
        always_show=True,
      ),
    ],
    "reconciled": liquid["is_reconciled"],
  }


def k3_cash_flow_input(report: Mapping[str, Any]) -> K3CashFlowInput | None:
  """The report's kassaflödesanalys for the document, or None when it is left out."""
  cash_flow = report.get("kassaflodesanalys")
  if not cash_flow:
    return None
  statement = cash_flow.get("statement")
  return k3_cash_flow_from_statement(statement) if statement else k3_cash_flow_from_summary(cash_flow)


def k3_forvaltningsberattelse_items(report: Mapping[str, Any]) -> list[K3ForvaltningsberattelseText]:
  """The K3 3.7 items and other förvaltningsberättelse texts by fdr concept; an item without a heading or a text is left out."""
  items = report.get("k3_forvaltningsberattelse") or []
  return [
    {"concept": item.get("concept"), "heading": item["heading"], "text": item["text"]}
    for item in items
    if item and isinstance(item.get("heading"), str) and isinstance(item.get("text"), str)
  ]
