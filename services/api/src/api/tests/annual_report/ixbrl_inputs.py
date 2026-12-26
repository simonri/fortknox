"""The iXBRL inputs of Accounted's ixbrl/__tests__/fixtures.ts: the small AB of trial_balance_years.py mapped through the real k2 mapper,
under K2 and under K3, and with a complete note on anläggningstillgångar. And how a test reads the facts of a generated document."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal, cast
from xml.etree import ElementTree

from api.annual_report.anlaggningstillgangar_note import AnlaggningAsset
from api.annual_report.asset_note_figures import AssetDepreciationFigures
from api.annual_report.ixbrl.build_input import PROGRAMVARA_NAMN, PROGRAMVARA_VERSION
from api.annual_report.ixbrl.document.generate import generate_ixbrl_document
from api.annual_report.ixbrl.document.layout import GeneratedIxbrl
from api.annual_report.ixbrl.document.statements import k2_asset_post_label
from api.annual_report.ixbrl.k2_mapper import K2_BR_MAPPINGS, ConceptAmount, k2_br_post_for_account, map_trial_balances_to_k2
from api.annual_report.ixbrl.k3_adapters import k3_cash_flow_from_statement, k3_equity_from_specification
from api.annual_report.ixbrl.types import IxbrlArsredovisningInput
from api.annual_report.k2_fixed_asset_note import FixedAssetNoteRows, FixedAssetNoteTable, build_k2_fixed_asset_tables, fixed_asset_note_body
from api.annual_report.ledger_fixed_asset_notes import WriteDownsOutsideRegister
from api.annual_report.trial_balance import TrialBalancePair
from api.closing.asset_write_downs import WriteDownMovement
from api.common.shared_types import AssetAcquisitionType
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS, tb_row

type Input = dict[str, Any]


def amount(current: int, previous: int | None = None) -> ConceptAmount:
  return ConceptAmount(Decimal(current), None if previous is None else Decimal(previous))


def _with_rows(pair: TrialBalancePair, rows: Sequence[Any]) -> TrialBalancePair:
  """A year with more balance accounts on the books, before and after the closing entry alike."""
  return TrialBalancePair(full=[*pair.full, *rows], pre_closing=[*pair.pre_closing, *rows])


def make_input(*, extra_current: Sequence[Any] = (), extra_previous: Sequence[Any] = ()) -> Input:
  """`extra_current` and `extra_previous`: balance accounts on top of the fixture's (they must balance among themselves)."""
  mapping = map_trial_balances_to_k2(_with_rows(CURRENT, extra_current), _with_rows(PREVIOUS, extra_previous))
  revenue, result = mapping.rr["Nettoomsattning"], mapping.totals.resultat_efter_finansiella_poster
  return {
    "company": {"name": "Testbolaget AB", "org_number": "556999-9997", "registered_office": "Sundsvall"},
    "period": {"start": "2025-01-01", "end": "2025-12-31"},
    "previous_period": {"start": "2024-01-01", "end": "2024-12-31"},
    "is_first_fiscal_year": False,
    "rr": dict(mapping.rr),
    "br": dict(mapping.br),
    "totals": mapping.totals,
    "forvaltningsberattelse": {
      "allmant_om_verksamheten": "Bolaget bedriver konsultverksamhet inom IT.\n\nBolaget har sitt säte i Sundsvall.",
      "vasentliga_handelser": "Inga väsentliga händelser har inträffat under räkenskapsåret.",
      # Rows 0/1 mirror the mapper (duplicate facts with the RR must be value-identical, TA §2.7.3): the override build_input applies.
      "flerarsoversikt": [
        _overview_row("2025", revenue.current, result.current, 64.5),
        _overview_row("2024", revenue.previous, result.previous, 49.4),
        _overview_row("2023", 300_000, 25_000, 41.0),
      ],
      "flerars_perioder": [{"start": f"{year}-01-01", "end": f"{year}-12-31"} for year in (2025, 2024, 2023)],
      "eget_kapital": {
        "aktiekapital": {"ib": 25_000, "ub": 25_000},
        "balanserat_resultat": {"ib": 60_000, "ub": 100_000},
        "arets_resultat": {"ib": 40_000, "ub": 120_000},
        "totalt": {"ib": 125_000, "ub": 245_000},
        "ovriga_poster": {"ib": 0, "ub": 0},
        "balanseras_i_ny_rakning": 40_000,
        "utdelning": 0,
        "forandring_aktiekapital": 0,
        "ovrig_forandring_balanserat": 0,
        "arets_resultat_rorelse": 120_000,
      },
      "resultatdisposition": {
        "balanserat_resultat": 100_000,
        "overkursfond": 0,
        "arets_resultat": 120_000,
        "summa": 220_000,
        "utdelning": 0,
        "balanseras_i_ny_rakning": 220_000,
        "kommentar": "Styrelsen föreslår att årets resultat balanseras i ny räkning.",
      },
    },
    "noter": [
      _note(
        1,
        "Redovisnings- och värderingsprinciper",
        "Årsredovisningen är upprättad i enlighet med Årsredovisningslagen och Bokföringsnämndens allmänna råd BFNAR 2016:10 Årsredovisning i "
        + "mindre företag (K2).",
      ),
      _note(2, "Medelantal anställda", "Medelantalet anställda har uppgått till 2."),
      _note(3, "Långfristiga skulder", "Inga skulder förfaller senare än fem år efter balansdagen."),
      _note(4, "Ställda säkerheter", "Inga."),
      _note(5, "Eventualförpliktelser", "Inga."),
      _note(6, "Koncernförhållanden", "Moderföretag: Moderbolaget AB."),
    ],
    "disclosures": {
      "long_term_debt_over_five_years": 0,
      "securities_pledged": "Inga.",
      "contingent_liabilities": "Inga.",
      "parent_company": "Moderföretag: Moderbolaget AB.",
    },
    "medelantal_anstallda": {"current": 2, "previous": 1},
    "underskrifter": {
      "ort": "Sundsvall",
      "dateringsdatum": "2026-02-20",
      "signers": [
        {"first_name": "Karl", "last_name": "Karlsson", "role": "Styrelseledamot", "signed_date": "2026-02-20"},
        {"first_name": "Karin", "last_name": "Olsson", "role": "Verkställande direktör", "signed_date": "2026-02-21"},
      ],
      "har_vd": True,
    },
    "faststallelseintyg": {
      "arsstamma_datum": "2026-03-15",
      "resultatdisposition_outcome": "proposal_approved",
      "resultatdisposition_decision": None,
      "signer_first_name": "Karl",
      "signer_last_name": "Karlsson",
      "signer_role": "Styrelseledamot",
      "genererat_datum": "2026-02-25",
    },
    "programvara": {"namn": PROGRAMVARA_NAMN, "version": PROGRAMVARA_VERSION},
    "entry_point_id": "k2-ab-risbs-2024-09-12",
    "warnings": [],
  }


def _overview_row(year: str, revenue: Any, result: Any, soliditet: float) -> Input:
  return {"year": year, "nettoomsattning": revenue, "resultat_efter_finansiella_poster": result, "soliditet_pct": soliditet}


def _note(number: int, title: str, body: str) -> Input:
  return {"number": number, "title": title, "body": body}


# The kassaflödesanalys of the K3 company: every line of the statement it does not name is zero.
_CASH_FLOW = {
  "rorelseresultat": 154_340,
  "justeringar_ej_kassaflode": 20_000,
  "erhallen_ranta": 1_000,
  "erlagd_ranta": -4_000,
  "betald_inkomstskatt": -1_340,
  "kassaflode_fore_rorelsekapital": 170_000,
  "forandring_rorelsefordringar": -50_000,
  "forandring_rorelseskulder": -35_000,
  "kassaflode_lopande": 85_000,
  "arets_kassaflode": 85_000,
  "likvida_medel_ib": 185_000,
  "likvida_medel_ub": 270_000,
}


def _equity_post(concept: str, label: str, opening: int, closing: int, **movements: int) -> Input:
  return {
    "concept": concept,
    "label": label,
    "bound": concept == "Aktiekapital",
    "opening": opening,
    "closing": closing,
    "movements": movements,
  }


def make_k3_input() -> Input:
  """The same company under K3 (entry point K3 AB risbs 2021-10-31): one K3 post of its own (a 5 000 kr uppskjuten skattefordran carved
  out of the kundfordringar, totals adjusted), the equity specification from the ledger (last year's result carried forward, this year's
  result) and a chapter 7 kassaflödesanalys that ties to likvida medel (185 000 to 270 000)."""
  ixbrl = make_input()
  ixbrl["entry_point_id"] = "k3-ab-risbs-2021-10-31"
  ixbrl["br"] |= {"Kundfordringar": amount(45_000, 0), "UppskjutenSkattefordran": amount(5_000, 0)}
  moved = {"finansiella_anlaggningstillgangar": 5_000, "anlaggningstillgangar": 5_000, "kortfristiga_fordringar": -5_000, "omsattningstillgangar": -5_000}
  for total, delta in moved.items():
    set_total(ixbrl, total, getattr(ixbrl["totals"], total).current + delta)
  ixbrl["noter"][0]["body"] = "Årsredovisningen är upprättad i enlighet med årsredovisningslagen och BFNAR 2012:1 Årsredovisning och koncernredovisning (K3)."
  specification = {
    "kinds": ["resultatdisposition", "utdelning", "arets_resultat"],
    "current": {
      "posts": [
        _equity_post("Aktiekapital", "Aktiekapital", 25_000, 25_000),
        _equity_post("BalanseratResultat", "Balanserat resultat", 60_000, 100_000, resultatdisposition=40_000),
        _equity_post("AretsResultatEgetKapital", "Årets resultat", 40_000, 120_000, resultatdisposition=-40_000, arets_resultat=120_000),
      ]
    },
  }
  ixbrl["k3"] = {
    "forvaltningsberattelse": [
      {
        "concept": "UppgiftAgareMerAnTioProcentAndelarRoster",
        "heading": "Ägarförhållanden",
        "text": "Bolaget ägs till 100 procent av Moderbolaget AB.",
      }
    ],
    "equity": k3_equity_from_specification(specification, ixbrl["br"]),
    "cash_flow": k3_cash_flow_from_statement({"current": {"amounts": _CASH_FLOW, "reconciliation": {"is_reconciled": True}}, "previous": None}),
    "balance_sheet_source": "k3_presentation",
  }
  return ixbrl


# The jämförelseår of the K3 company's equity specification (2024: last year's 25 000 kr result carried forward).
K3_EQUITY_PREVIOUS_YEAR: Input = {
  "posts": [
    _equity_post("Aktiekapital", "Aktiekapital", 25_000, 25_000),
    _equity_post("BalanseratResultat", "Balanserat resultat", 35_000, 60_000, resultatdisposition=25_000),
    _equity_post("AretsResultatEgetKapital", "Årets resultat", 25_000, 40_000, resultatdisposition=-25_000, arets_resultat=40_000),
  ]
}

# ---- a complete anläggningstillgångar note ---------------------------------
#
# Bolagsverket's test criterion for the note (Testunderlag för K2-årsredovisning 5.0, 2024-09-12): one post where every concept
# of its note is tagged and holds a value other than zero. Maskiner och andra tekniska anläggningar here. The register tells a
# machine held, one sold, and four that came in during the year, one of each acquisition type; the write-down accounts hold more
# than the register; the rest is stated.


def _figures(ib_ack: int, arets_avskrivning: int, avgaende_ack: int = 0) -> AssetDepreciationFigures:
  return AssetDepreciationFigures(Decimal(ib_ack), Decimal(arets_avskrivning), Decimal(avgaende_ack))


def _write_downs(opening: int, written_down: int, reversed_: int, disposed: int, closing: int) -> WriteDownMovement:
  return WriteDownMovement(Decimal(opening), Decimal(written_down), Decimal(reversed_), Decimal(disposed), Decimal(closing))


def _machine(cost: int, figures: AssetDepreciationFigures) -> AnlaggningAsset:
  return {
    "category": "machinery",
    "acquisition_date": "2020-01-01",
    "acquisition_cost": Decimal(cost),
    "salvage_value": Decimal(0),
    "useful_life_months": 600,
    "disposed_at": None,
    "bas_asset_account": "1210",
    "figures": figures,
  }


def _came_in(acquisition_type: AssetAcquisitionType, acquisition_date: str, cost: int, figures: AssetDepreciationFigures) -> AnlaggningAsset:
  return {**_machine(cost, figures), "acquisition_type": acquisition_type, "acquisition_date": acquisition_date}


_MACHINES: list[AnlaggningAsset] = [
  {**_machine(2_000_000, _figures(200_000, 40_000)), "write_downs": _write_downs(80_000, 30_000, 10_000, 0, 100_000)},
  {**_machine(400_000, _figures(60_000, 6_000, 66_000)), "disposed_at": "2025-09-30", "write_downs": _write_downs(20_000, 0, 0, 20_000, 0)},
  _came_in("purchase", "2025-05-01", 900_000, _figures(0, 12_000)),
  _came_in("business_acquisition", "2025-03-01", 150_000, _figures(0, 5_000)),
  # Taken over with 45 000 already depreciated.
  _came_in("merger", "2025-06-01", 250_000, _figures(45_000, 8_000)),
  # Moved in from another post with 5 000 already depreciated.
  _came_in("reclassification", "2025-07-01", 70_000, _figures(5_000, 3_000)),
]

COMPLETE_NOTE_POST = "MaskinerAndraTekniskaAnlaggningar"

# Every row a user can state for the post, each with an amount of its own.
COMPLETE_NOTE_STATED_ROWS: FixedAssetNoteRows = {
  COMPLETE_NOTE_POST: {
    "cost.omrakningsdifferenser": Decimal(-8_000),
    "depreciation.omrakningsdifferenser": Decimal(2_000),
    "impairment.fusion": Decimal(11_000),
    "impairment.forsaljningar": Decimal(4_000),
    "impairment.omklassificeringar": Decimal(6_000),
    "impairment.omrakningsdifferenser": Decimal(1_500),
  }
}

# What the post's write-down accounts hold beyond the register: 20 000 from before Accounted, 11 000 taken over in the fusion, and
# 11 500 that left with a machine sold, an omklassificering and an omräkning (the stated nedskrivning rows).
_COMPLETE_NOTE_WRITE_DOWNS_OUTSIDE = WriteDownsOutsideRegister(opening=Decimal(20_000), written=Decimal(11_000), released=Decimal(11_500))

# The post on the books at the start and at the end of the year, written out by hand and not read off the note, so the tie between
# the two is a check of the note's arithmetic:
#   anskaffningsvärden 2 400 000 + 900 000 + 150 000 + 250 000 - 400 000 + 70 000 - 8 000 = 3 362 000
#   avskrivningar 260 000 + 45 000 - 66 000 + 5 000 + 74 000 - 2 000 = 316 000
#   nedskrivningar 120 000 + 11 000 - 24 000 - 10 000 - 6 000 + 30 000 - 1 500 = 119 500
COMPLETE_NOTE_BOOKS = {
  "opening": {"cost": 2_400_000, "depreciation": 260_000, "impairment": 120_000},
  "closing": {"cost": 3_362_000, "depreciation": 316_000, "impairment": 119_500},
}


def fixed_asset_tables(
  assets: Sequence[AnlaggningAsset],
  stated: FixedAssetNoteRows | None = None,
  outside_write_downs: Mapping[str, WriteDownsOutsideRegister] | None = None,
) -> list[FixedAssetNoteTable]:
  """The K2 note tables of register assets and stated rows, as build_data builds them."""
  return build_k2_fixed_asset_tables(
    assets=assets,
    period_start="2025-01-01",
    period_end="2025-12-31",
    stated=stated or {},
    post_of_account=lambda account: k2_br_post_for_account(account, "aktiebolag"),
    label_of_post=lambda post: k2_asset_post_label(post) or post,
    post_order=[mapping.concept for mapping in K2_BR_MAPPINGS],
    outside_write_downs=outside_write_downs,
  )


def complete_fixed_asset_tables() -> list[FixedAssetNoteTable]:
  return fixed_asset_tables(_MACHINES, COMPLETE_NOTE_STATED_ROWS, {COMPLETE_NOTE_POST: _COMPLETE_NOTE_WRITE_DOWNS_OUTSIDE})


def make_complete_fixed_asset_note_input() -> Input:
  """make_input with the complete note and the machines on the books (COMPLETE_NOTE_BOOKS), financed by a long-term loan: the
  balance sheet balances in both years and the note's redovisat värde is its post."""
  tables = complete_fixed_asset_tables()

  def books(at: Literal["opening", "closing"]) -> list[dict[str, Any]]:
    cost, depreciation, impairment = (COMPLETE_NOTE_BOOKS[at][block] for block in ("cost", "depreciation", "impairment"))
    return [
      tb_row("1210", cost, 0, "Maskiner och andra tekniska anläggningar"),
      tb_row("1218", 0, impairment, "Ackumulerade nedskrivningar på maskiner och andra tekniska anläggningar"),
      tb_row("1219", 0, depreciation, "Ackumulerade avskrivningar på maskiner och andra tekniska anläggningar"),
      tb_row("2350", 0, cost - depreciation - impairment, "Andra långfristiga skulder till kreditinstitut"),
    ]

  ixbrl = make_input(extra_current=books("closing"), extra_previous=books("opening"))
  note = _note(len(ixbrl["noter"]) + 1, "Anläggningstillgångar", fixed_asset_note_body(tables))
  ixbrl["noter"].append(note | {"fixed_assets": tables})
  return ixbrl


def set_total(ixbrl: Input, total: str, current: Any, **previous: Any) -> None:
  """The year's figure of a subtotal or total, the jämförelseår's kept unless given."""
  ixbrl["totals"] = replace(ixbrl["totals"], **{total: replace(getattr(ixbrl["totals"], total), current=Decimal(current), **previous)})


def generate(ixbrl: Input) -> GeneratedIxbrl:
  return generate_ixbrl_document(cast(IxbrlArsredovisningInput, ixbrl))


def assert_well_formed(xhtml: str) -> None:
  ElementTree.fromstring(xhtml.encode())


@dataclass(frozen=True)
class Fact:
  """An ix:nonFraction of a document."""

  name: str
  context: str
  # The text between the tags, always without a sign.
  shown: str
  # The attributes as written, in order.
  attrs: str
  # The value the fact reports: the text, scaled and signed.
  value: Decimal
  # The half-width of what the fact claims: 0.5 at decimals 0, 500 at decimals -3.
  slack: Decimal
  # A presentational minus right before the element.
  minus_shown: bool


def numeric_facts(xhtml: str) -> list[Fact]:
  facts: list[Fact] = []
  for before, attrs, shown in re.findall(r"(.)<ix:nonFraction ([^>]*)>([^<]*)</ix:nonFraction>", xhtml):
    attr = dict(re.findall(r'(\w+)="([^"]*)"', attrs))
    figure = Decimal(shown.replace(" ", "").replace(",", ".")).scaleb(int(attr["scale"]))
    facts.append(
      Fact(
        name=attr["name"].partition(":")[2],
        context=attr["contextRef"],
        shown=shown,
        attrs=attrs,
        value=-figure if attr.get("sign") == "-" else figure,
        slack=Decimal("0.5").scaleb(-int(attr["decimals"])),
        minus_shown=before == "−",
      )
    )
  return facts


def facts_of(xhtml: str, name: str, context: str) -> list[Fact]:
  return [fact for fact in numeric_facts(xhtml) if (fact.name, fact.context) == (name, context)]


def text_facts(xhtml: str, name: str) -> list[str]:
  """Inner text of every ix:nonNumeric fact with this QName."""
  return re.findall(rf'<ix:nonNumeric[^>]*name="{name}"[^>]*>(.*?)</ix:nonNumeric>', xhtml, re.DOTALL)
