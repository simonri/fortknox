"""Record the closing.api.05 (part 2) fixtures from Accounted (PLAN §6.2): whole K2 and K3 iXBRL documents, the pages markup prints on,
the text helpers, the K3 seams and the layout of the kassaflödesanalys.

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api05_ixbrl.py    # writes ixbrl_*.expected.json.gz
"""

import json
import os
import random
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OUT = ROOT / "services/api/src/api/tests/parity/closing"
IXBRL = ROOT / "services/api/src/api/annual_report/ixbrl"
SOURCE = Path(os.environ.get("ACCOUNTED_SRC", Path.home() / ".cache/fortknox/accounted-parity")) / "src/lib/bokslut/ixbrl"

CASH_FLOW = [
  "Rorelseresultat",
  "AretsResultat",
  "BetaldSkatt",
  "ErlagdRanta",
  "KassaflodeLopandeVerksamheten",
  "UtbetaldUtdelningKassaflode",
  None,
  "FinnsInte",
]
ROLES = ["VD", "Styrelseordförande", " verkställande  direktör ", "Styrelsesuppleant", "Kassör"]
SOLIDITET = [None, 35.5, 64.25, -12.35, 0, 1000.05]
RENAMED = [
  "OvrigaBokslutsdispositioner",
  "AndraBokslutsdispositioner",
  "OvrigaObeskattadeReserver",
  "AndraObeskattadeReserver",
  "ForskottImmateriellaAnlaggningstillgangar",
]
SUMMARY = {
  "lopande": [
    "resultat_efter_finansiella_poster",
    "avskrivningar",
    "ovriga_ej_kassaflodesposter",
    "skatt_betald",
    "koncernbidrag",
    "delta_varulager",
    "delta_kortfristiga_fordringar",
    "delta_kortfristiga_skulder",
    "ovriga_poster",
    "total",
  ],
  "investerings": ["forvarv_anlaggningar", "avyttring_anlaggningar", "kortfristiga_placeringar", "total"],
  "finansierings": ["delta_lan", "nyemission", "erhallna_aktieagartillskott", "utdelningar", "total"],
}

type Row = dict[str, object]
type Json = object

POSTS = sorted(set(re.findall(r"'([A-Z][A-Za-z0-9]+)'", (SOURCE / "document/statements.ts").read_text())))
TOTALS = re.findall(r"^  (\w+): ConceptAmount$", (IXBRL / "k2_mapper.py").read_text(), re.MULTILINE)
EQUITY = [
  "Aktiekapital",
  "EjRegistreratAktiekapital",
  "OverkursfondBunden",
  "Uppskrivningsfond",
  "Reservfond",
  "Kapitalandelsfond",
  "FondUtvecklingsutgifter",
  "Overkursfond",
  "FondVerkligtVarde",
  "BalanseratResultat",
  "AretsResultatEgetKapital",
]
KINDS = [
  "rattelse_av_fel",
  "andrad_redovisningsprincip",
  "resultatdisposition",
  "utdelning",
  "aktieagartillskott",
  "aterbetalt_tillskott",
  "nyemission",
  "fondemission",
  "uppskrivning",
  "verkligt_varde",
  "omforing",
  "ovrigt",
  "arets_resultat",
]
DEPRECIATED = ["Goodwill", "ByggnaderMark", "MaskinerAndraTekniskaAnlaggningar", "InventarierVerktygInstallationer"]
MOVEMENTS = {
  "cost": ["inkop", "rorelseforvarv", "fusion", "forsaljningar", "omklassificeringar", "omrakningsdifferenser"],
  "depreciation": ["fusion", "forsaljningar", "omklassificeringar", "arets", "omrakningsdifferenser"],
  "impairment": ["fusion", "forsaljningar", "aterforda", "omklassificeringar", "arets", "omrakningsdifferenser"],
}
WORDS = (
  'Bolaget bedriver konsultverksamhet inom IT & handel med <varor> i Sundsvall "kvalitet" året 2025 som-har-bindestreck à la '
  + "10\u00a0000 kr WWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWW % § ½ 漢字 anläggningstillgångar och"
).split(" ")


def words(rng: random.Random, top: int) -> str:
  return " ".join(rng.choices(WORDS, k=rng.randint(1, top)))


def text(rng: random.Random) -> str:
  """Paragraphs the way a user writes them: single and double newlines, CRLF, stray white space, a pasted control character."""
  gaps = ["\n", "\n\n", "\r\n", "\r\n\r\n", "\n \t\n", "\n\n\n", "  ", "\x0b", "\u00a0\n"]
  return "".join(words(rng, rng.choice([6, 40, 160])) + rng.choice(gaps) for _ in range(rng.randint(1, 5)))


def money(rng: random.Random) -> int:
  return rng.choice([0, 1, 499, 500, 1_500, -500, rng.randrange(900), rng.randrange(-90_000, 900_000), rng.randrange(90_000_000)])


def amounts(rng: random.Random, names: list[str], share: float, *, first_year: bool) -> dict[str, Row]:
  return {name: {"current": money(rng), "previous": None if first_year else money(rng)} for name in names if rng.random() < share}


def equity(rng: random.Random, *, k3: bool, first_year: bool) -> Row:
  kinds = [kind for kind in KINDS if rng.random() < 0.6]
  names = [name for name in EQUITY if k3 or name not in ("Kapitalandelsfond", "FondUtvecklingsutgifter", "FondVerkligtVarde")]
  if not k3 and rng.random() < 0.1:
    names.append("Medlemsinsatser")

  def posts() -> list[Row]:
    return [
      {
        "concept": name,
        "label": name,
        "bound": rng.random() < 0.5,
        "opening": money(rng),
        "closing": money(rng),
        "movements": {kind: money(rng) for kind in kinds if rng.random() < 0.4},
      }
      for name in names
      if rng.random() < rng.choice([0.0, 0.3, 0.6, 1.0])
    ]

  return {
    "source": "ledger",
    "kinds": [{"kind": kind, "label": f"Rad {kind} & <mer>"} for kind in kinds],
    "posts": posts(),
    "placement": rng.choice(["management_report", "separate_statement"]) if k3 else "management_report",
    "previous": posts() if k3 and not first_year and rng.random() < 0.6 else None,
  }


def collapsed_equity(rng: random.Random) -> Row:
  def pair() -> Row:
    return {"ib": money(rng), "ub": money(rng)}

  return {
    **{column: pair() for column in ("aktiekapital", "balanserat_resultat", "arets_resultat", "totalt")},
    "ovriga_poster": rng.choice([{"ib": 0, "ub": 0}, pair()]),
    **{
      movement: rng.choice([0, money(rng)])
      for movement in ("balanseras_i_ny_rakning", "utdelning", "forandring_aktiekapital", "ovrig_forandring_balanserat", "arets_resultat_rorelse")
    },
  }


def fixed_assets(rng: random.Random, br: dict[str, Row]) -> list[Row]:
  tables: list[Row] = []
  for post in rng.sample([*DEPRECIATED, "PagaendeNyanlaggningar", "FinnsInte", None], rng.randint(1, 5)):
    blocks: list[Row] = []
    for block in rng.sample(list(MOVEMENTS), rng.randint(1, 3)):
      rows: list[Row] = [{"key": f"{block}.opening", "kind": "opening", "label": "Ingående", "amount": rng.choice([0, money(rng)]), "effect": 1}]
      rows += [
        {"key": f"{block}.{name}", "kind": "movement", "label": f"Rörelse {name}", "amount": rng.choice([money(rng), ore(rng)]), "effect": rng.choice([1, -1])}
        for name in MOVEMENTS[block]
        if rng.random() < 0.5
      ]
      rows.append({"key": f"{block}.closing", "kind": "closing", "label": "Utgående", "amount": money(rng), "effect": 1})
      blocks.append({"key": block, "contra": block != "cost", "rows": rows})
    booked = br.get(str(post), {}).get("current", 0)
    carrying = booked if rng.random() < 0.6 else money(rng)
    tables.append({"post": post, "label": f"Post {post}", "blocks": blocks, "carrying": carrying})
  return tables


def notes(rng: random.Random, br: dict[str, Row]) -> list[Row]:
  titles = [
    "Redovisnings- och värderingsprinciper",
    "Medelantal anställda",
    "Långfristiga skulder",
    "Ställda säkerheter",
    "Eventualförpliktelser",
    "Koncernförhållanden",
    " Aktiekapital ",
    "Lån till ledande befattningshavare",
    "Övrig <not> & mer",
    "Väsentliga händelser",
  ]
  chosen: list[Row] = [{"title": title, "body": rng.choice(["", text(rng), text(rng)])} for title in rng.sample(titles, rng.randint(0, len(titles)))]
  if rng.random() < 0.5:
    chosen.append({"title": "Anläggningstillgångar", "body": "Texten", "fixed_assets": fixed_assets(rng, br)})
  if rng.random() < 0.5:
    kinds = [
      {"post": rng.choice([*DEPRECIATED, "FinnsInte", None]), "label": f"Slag {index} & <co>", "period": f"{index + 3} år"}
      for index in range(rng.randint(1, 4))
    ]
    listed = [f"{kind['label']}: {kind['period']}" for kind in kinds]
    chosen.append({"title": "Avskrivningar", "body": "\n".join(["Inledning & mer.", *listed, "", "Mark skrivs inte av."]), "depreciation_principles": kinds})
  return [{"number": index, **note} for index, note in enumerate(chosen, 1)]


def cash_flow(rng: random.Random, *, first_year: bool) -> Row:
  rows: list[Row] = []
  for section in ("lopande", "investering", "finansiering", "likvida_medel"):
    for concept in rng.sample(CASH_FLOW, rng.randint(0, 5)):
      kind = rng.choice(["line", "line", "subtotal", "total"])
      row: Row = {"key": f"{section}_{concept}", "section": section, "label": f"Rad {concept} &", "concept": concept, "kind": kind}
      previous = None if first_year or rng.random() < 0.2 else money(rng)
      rows.append(row | {"current": money(rng), "previous": previous, "always_show": rng.random() < 0.5})
  for key, instant in (("likvida_medel_ib", "start"), ("likvida_medel_ub", "end")):
    row = {"key": key, "section": "likvida_medel", "label": key, "concept": "LikvidaMedel", "kind": "line", "current": money(rng)}
    rows.append(row | {"previous": None if first_year else money(rng), "always_show": True, "instant": instant})
  return {"source": "chapter7", "rows": rows, "reconciled": True}


def signatures(rng: random.Random, *, revisor: bool) -> Row:
  signed = [None, "2026-02-20", "2026-03-01"]
  people = [
    {"first_name": rng.choice(["Karl", "Åsa & Co"]), "last_name": "Berg", "role": rng.choice([None, "VD", "Ordförande <1>"]), "signed_date": rng.choice(signed)}
    for _ in range(rng.randint(0, 4))
  ]
  if not revisor:
    return {"ort": rng.choice(["", "Umeå"]), "dateringsdatum": rng.choice(signed), "signers": people, "har_vd": rng.random() < 0.5}
  revisorer = [
    {
      "first_name": "Rut",
      "last_name": "Rev",
      "titel": "Auktoriserad revisor",
      "signed_date": rng.choice(signed),
      "huvudansvarig": rng.choice([None, True, False]),
    }
    for _ in range(rng.randint(0, 3))
  ]
  opinions = [None, *re.findall(r"^  (\w+): \{$", (SOURCE / "revisorspateckning.ts").read_text(), re.MULTILINE)]
  return {"revisorer": revisorer, "revisionsbolag": rng.choice([None, "Revision & Co AB"]), "opinion": rng.choice(opinions)}


def document(rng: random.Random, *, k3: bool) -> Row:
  first_year, broken = rng.random() < 0.15, rng.random() < 0.25
  spans = [(f"{y}-05-01", f"{y + 1}-04-30") if broken else (f"{y}-01-01", f"{y}-12-31") for y in range(rng.choice([2023, 2025]), 2019, -1)]
  periods = [{"start": start, "end": end} for start, end in spans]
  br = amounts(rng, POSTS, rng.choice([0.2, 0.9]), first_year=first_year)
  years = 1 if first_year else rng.choice([0, 1, 2, 3, 4])
  intyg: Row = {
    "arsstamma_datum": rng.choice([None, "2026-03-15"]),
    "resultatdisposition_outcome": rng.choice([None, "proposal_approved", "alternative_decision"]),
    "resultatdisposition_decision": rng.choice([None, "Årsstämman beslöt <annat>."]),
    "signer_first_name": "Karl",
    "signer_last_name": "Berg",
    "signer_role": rng.choice(ROLES) if rng.random() < 0.5 else "Styrelseledamot",
    "genererat_datum": "2026-02-25",
  }
  specification = equity(rng, k3=k3, first_year=first_year)
  medelantal = rng.choice([0, 2, 2.5, 13, 0.25, 1.05])
  share_capital = {"aktiekapital": rng.choice([25_000, 100_000, 33_333.5]), "antal_aktier": rng.choice([1000, 3, 500_000])}
  if rng.random() < 0.5:
    br["Aktiekapital"] = {"current": share_capital["aktiekapital"], "previous": None}
  pateckning = signatures(rng, revisor=True)
  return {
    "company": {
      "name": rng.choice(["Testbolaget AB", 'Å & Ä "Bygg" AB']),
      "org_number": rng.choice(["5569999997", "556999-9997"]),
      "registered_office": rng.choice([None, " ", " Umeå "]),
    },
    "period": periods[0],
    "previous_period": None if first_year else periods[1],
    "is_first_fiscal_year": first_year,
    "rr": amounts(rng, POSTS, rng.choice([0.2, 0.9]), first_year=first_year),
    "br": br,
    "totals": amounts(rng, TOTALS, 1.0, first_year=first_year),
    "forvaltningsberattelse": {
      "allmant_om_verksamheten": text(rng),
      "vasentliga_handelser": text(rng),
      "flerarsoversikt": [
        {"year": str(2025 - index), "nettoomsattning": money(rng), "resultat_efter_finansiella_poster": money(rng), "soliditet_pct": rng.choice(SOLIDITET)}
        for index in range(years)
      ],
      "flerars_perioder": periods[:years],
      **({"flerarsoversikt_tkr": True} if rng.random() < 0.4 else {}),
      "eget_kapital": collapsed_equity(rng),
      **({"eget_kapital_specifikation": specification} if not k3 and rng.random() < 0.6 else {}),
      "resultatdisposition": {
        **{name: money(rng) for name in ("balanserat_resultat", "arets_resultat", "summa", "balanseras_i_ny_rakning")},
        **{name: rng.choice([0, money(rng)]) for name in ("overkursfond", "utdelning")},
        "kommentar": rng.choice([None, " ", text(rng)]),
      },
      "kontrollbalansrakning_upprattad": rng.random() < 0.3,
    },
    "noter": notes(rng, br),
    "disclosures": {
      "long_term_debt_over_five_years": money(rng),
      "securities_pledged": "Inga.",
      "contingent_liabilities": words(rng, 60),
      "parent_company": rng.choice([None, "Moderföretag: Moder & Co AB."]),
      "aktiekapital_not": rng.choice([None, share_capital]),
    },
    "medelantal_anstallda": {"current": medelantal, "previous": rng.choice([None, 1, 1.75])},
    "underskrifter": signatures(rng, revisor=False),
    **({"revisorspateckning": pateckning} if rng.random() < 0.6 else {}),
    **(
      {
        "k3": {
          "forvaltningsberattelse": [
            {"concept": concept, "heading": f"Rubrik & {concept}", "text": rng.choice([" ", text(rng)])}
            for concept in ("UppgiftAgareMerAnTioProcentAndelarRoster", "Aktiekapital", "FinnsInte", None)
            if rng.random() < 0.6
          ],
          "equity": specification,
          "cash_flow": cash_flow(rng, first_year=first_year) if rng.random() < 0.8 else None,
          "balance_sheet_source": "k3_presentation",
        }
      }
      if k3
      else {}
    ),
    "faststallelseintyg": intyg,
    "programvara": {"namn": 'Leverantör AB - "Produkt"', "version": "1.0"},
    "entry_point_id": "k3-ab-risbs-2021-10-31" if k3 else "k2-ab-risbs-2024-09-12",
    "warnings": ["Redan varnad."],
  }


def markup(rng: random.Random) -> str:
  def escaped(top: int) -> str:
    return words(rng, top).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

  def table() -> str:
    figure = f'<td class="num">{rng.choice(["", "−"])}<ix:nonFraction name="a:b">{rng.choice(["", "0", "1 234", "99 999 999"])}</ix:nonFraction></td>'
    rows = "".join(
      f'<tr{rng.choice(["", ' class="total"', ' class="subtotal"', ' class="section"'])}><th scope="row">{escaped(30)}</th>{figure * rng.randint(0, 4)}</tr>'
      for _ in range(rng.randint(1, 45))
    )
    return f"<table>{rows}</table>"

  pieces: list[Callable[[], str]] = [
    table,
    lambda: f"<p>{'<br/>'.join(escaped(90) for _ in range(rng.randint(1, 4)))}</p>",
    lambda: f"<h{(level := rng.randint(1, 4))}>{escaped(20)}</h{level}>",
    lambda: escaped(40),
    lambda: f"<div><ix:nonNumeric><p>{escaped(400)}</p>\n<p>{escaped(20)}</p></ix:nonNumeric>{escaped(9)}</div>",
    lambda: f'<ix:tuple name="a" tupleID="b"/><span class="nowrap">{escaped(4)}</span>',
  ]
  return "\n".join(rng.choice(pieces)() for _ in range(rng.randint(1, 5)))


def ore(rng: random.Random) -> float:
  return rng.choice([0, 0.5, 1.5, -0.5, -2.5, rng.randrange(-900_000, 900_000) / 100, rng.randrange(-9_000, 9_000)])


def seams(rng: random.Random) -> list[Json]:
  br = {name: {"current": rng.choice([0, money(rng)]), "previous": rng.choice([None, 0, money(rng)])} for name in [*EQUITY, *RENAMED] if rng.random() < 0.7}

  def year() -> Row:
    posts = [
      {"concept": name, "label": name, "bound": True, "opening": ore(rng), "closing": ore(rng), "movements": {kind: ore(rng) for kind in rng.sample(KINDS, 3)}}
      for name in rng.sample(EQUITY, 4)
    ]
    return {"posts": posts}

  report: Row = {}
  if rng.random() < 0.6:
    placement = rng.choice([{}, {"placement": "management_report"}, {"placement": "separate_statement"}])
    report["equity_specification"] = {"kinds": rng.sample(KINDS, 5), "current": year(), "previous": rng.choice([None, year()]), **placement}
  lines = re.findall(r"key: '(\w+)'", (SOURCE.parents[1] / "reports/kassaflodesanalys-layout.ts").read_text())

  def statement() -> Row:
    return {"amounts": {key: ore(rng) for key in lines if rng.random() < 0.8}, "reconciliation": {"is_reconciled": rng.random() < 0.8}}

  if rng.random() < 0.8:
    kfa: Row = {part: {key: ore(rng) for key in keys if rng.random() < 0.9} for part, keys in SUMMARY.items()}
    kfa |= {"total_cash_flow": ore(rng), "reconciliation": {"opening_cash_1xxx": ore(rng), "closing_cash_1xxx": ore(rng), "is_reconciled": rng.random() < 0.5}}
    if rng.random() < 0.6:
      kfa["statement"] = {"current": statement(), "previous": rng.choice([None, statement()])}
    report["kassaflodesanalys"] = kfa
  return [report, br, rng.choice(["k2", "k3"])]


def helpers(rng: random.Random) -> list[Json]:
  roles = ["VD", "vd ", "Styrelseordförande", "verkställande\u00a0direktör", "Kassör"]
  return [rng.choice([text(rng), rng.choice(roles)]), rng.choice([ore(rng), money(rng), rng.randrange(-99_999, 99_999) / 1000])]


def record(name: str, export: str, count: int, case: Callable[[random.Random], list[Json]]) -> None:
  rng = random.Random(f"closing.api.05 {name}")
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": case(rng)} for _ in range(count)]}))
    command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_ixbrl_oracle.ts"), export, str(inputs)]
    command += ["--out", str(OUT / f"{name}.expected.json.gz"), "--conditions", "react-server"]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  record("ixbrl_k2_documents", "document", 50, lambda rng: [document(rng, k3=False)])
  record("ixbrl_k3_documents", "document", 50, lambda rng: [document(rng, k3=True)])
  record("ixbrl_pages", "pages", 200, lambda rng: [[markup(rng) for _ in range(rng.randint(1, 6))]])
  record("ixbrl_helpers", "helpers", 400, helpers)
  record("ixbrl_k3_seams", "seams", 300, seams)
  record("kassaflodesanalys_layout", "layout", 1, lambda _: [])


if __name__ == "__main__":
  main()
