"""Record the closing.api.01 (part 2) fixtures from Accounted (PLAN §6.2): the årsredovisning PDFs, the depreciation
figures of the note on anläggningstillgångar and the engine behind them.

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api01_pdf.py   # writes the *.expected.json.gz files

Fixtures (under closing/), TS export -> Python:
- arsredovisning_pdf: closing_annual_report_pdf_oracle.ts -> arsredovisning_document / arsredovisning_k3_document
- asset_note_figures: asset-note-figures.ts#computeAssetNoteFigures -> compute_asset_note_figures
- annual_depreciation: depreciation-engine.ts#computeAnnualDepreciation -> compute_annual_depreciation
- component_depreciation: component-depreciation.ts#computeComponentDepreciation -> compute_component_depreciation
- signature_date, round_thousands, pateckning_mening, version_pateckning_facts, build_revisorspateckning: the functions
  of the same names

Reports of both frameworks and both forms in the three renders, every optional part present and absent, texts of several
lines and with U+2212; assets acquired, split, disposed and partly depreciated before, during and after the year, plain
and per component, over short, long and ordinary fiscal years, with whole, broken, changed and missing histories.
"""

import json
import os
import random
import subprocess
import tempfile
from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"
MINUS = chr(0x2212)
AUDITORS = ["Auktoriserad revisor", "Godkänd revisor", "Huvudansvarig revisor", " huvudansvarig  REVISOR "]
BOARD = ["Styrelseledamot", "Styrelseordförande", "VD", "Verkställande direktör", "Revisorssuppleant"]
OPINIONS = ["unmodified", "modified", "avstyrkt_rr_br", "avstyrkt_rr", "avstyrkt_br", "avstyrkt_rr_varken_br", "avstyrkt_br_varken_rr"]
OPINIONS += ["varken_rr_br", "varken_rr", "varken_br"]
INSTANTS = ["2026-02-20", "2026-02-20T10:00:00Z", "2026-10-22T22:02:16.001+00:00", "2026-03-01T23:30:00Z", "2026-03-29T00:30:00+01:00"]
KINDS = ["rattelse_av_fel", "resultatdisposition", "utdelning", "aktieagartillskott", "aterbetalt_tillskott", "nyemission", "uppskrivning"]
KINDS += ["fondemission", "omforing", "ovrigt", "arets_resultat"]

type Row = dict[str, object]
type Cases = list[list[object]]


def _amount(rng: random.Random) -> float:
  return rng.choice([0, rng.randint(-5_000, 5_000), round(rng.uniform(-9_000_000, 9_000_000), 2), rng.randint(-20, 20) * 500, -0.4, 0.5, -0.5])


def _text(rng: random.Random) -> str:
  texts = ["Bolaget bedriver konsultverksamhet inom IT.", f"Resultatet blev {MINUS}7 301 kr.", "Rad ett\nRad två\n\nRad fyra", "Inga."]
  return rng.choice([*texts, "Styrelsen föreslår att årets resultat balanseras i ny räkning. " * 5])


def _statement(rng: random.Random, compared: bool) -> list[Row]:
  rows: list[Row] = []
  for index in range(rng.randint(0, 45)):
    row: Row = {"label": f"Post {index} & <b>", "current": _amount(rng), "previous": _amount(rng) if compared else None}
    if rng.random() < 0.2:
      row |= {"current": None, "previous": None, "is_heading": True}
    elif rng.random() < 0.3:
      row["is_total"] = True
    if rng.random() < 0.6:
      row["indent"] = rng.randint(0, 2)
    rows.append(row)
  return rows


def _equity_year(rng: random.Random, name: str) -> Row:
  def movements() -> Row:
    return {kind: _amount(rng) for kind in KINDS if rng.random() < 0.3}

  labels = ["Aktiekapital", "Balanserat resultat", "Årets resultat"][: rng.randint(1, 3)]
  posts = [{"concept": label, "label": label, "bound": False, "opening": _amount(rng), "movements": movements(), "closing": _amount(rng)} for label in labels]
  totals = {"opening": _amount(rng), "movements": movements(), "closing": _amount(rng)}
  return {"fiscal_period_id": "p", "name": name, "period_start": "", "period_end": "", "posts": posts, "totals": totals, "derived": False, "unclassified": []}


def _cash_flow(rng: random.Random) -> Row:
  def part(*keys: str) -> Row:
    return {key: _amount(rng) for key in (*keys, "total")}

  operating = ["resultat_efter_finansiella_poster", "avskrivningar", "ovriga_ej_kassaflodesposter", "delta_kortfristiga_fordringar", "delta_varulager"]
  operating += ["delta_kortfristiga_skulder", "skatt_betald", "koncernbidrag", "ovriga_poster"]
  cash = {key: _amount(rng) for key in ("opening_cash_1xxx", "closing_cash_1xxx", "delta_actual", "delta_calculated", "mismatch_amount")}
  return {
    "period_start": "2025-01-01",
    "period_end": "2025-12-31",
    "lopande": part(*operating),
    "investerings": part("forvarv_anlaggningar", "avyttring_anlaggningar", "kortfristiga_placeringar"),
    "finansierings": part("delta_lan", "utdelningar", "nyemission", "erhallna_aktieagartillskott"),
    "total_cash_flow": _amount(rng),
    "unclassified_accounts": ["2510", "8999"][: rng.randint(0, 2)],
    "reconciliation": {**cash, "is_reconciled": rng.random() < 0.5},
  }


def _signatures(rng: random.Random) -> list[Row]:
  roles = rng.choices(BOARD, k=rng.randint(0, 3)) + (rng.choices(AUDITORS, k=rng.randint(1, 2)) if rng.random() < 0.5 else [])
  rng.shuffle(roles)
  return [{"role": role, "name": rng.choice(["Anna Andersson", "Bo", ""]), "signed_at": rng.choice([None, *INSTANTS])} for role in roles]


def _report(rng: random.Random) -> Row:
  framework = rng.choice(["k2", "k3"])
  compared = rng.random() < 0.6
  management: Row = {
    "description": _text(rng),
    "important_events": _text(rng),
    "kontrollbalans_required": rng.random() < 0.3,
    "flerarsoversikt": [
      {"year": str(2022 + i), "net_revenue": _amount(rng), "result_after_financial": _amount(rng), "soliditet_pct": rng.choice([None, 80, 98.45, -12.25, 0.05])}
      for i in range(rng.randint(0, 4))
    ],
    "egen_kapital_changes": [{"label": label, "amount": _amount(rng)} for label in ("Aktiekapital", "Summa eget kapital")],
    "resultatdisposition": _text(rng),
    "proposed_dividend": 0,
    "resultatdisposition_amounts": {
      key: _amount(rng) for key in ("retained_earnings", "share_premium_reserve", "current_year_result", "total", "proposed_dividend", "carried_forward")
    },
    "agm_date": rng.choice([None, "2026-05-20"]),
    "agm_disposition_outcome": rng.choice([None, "proposal_approved", "alternative_decision"]),
    "agm_disposition_decision": rng.choice([None, f"Stämman beslutade om {MINUS}5 kr."]),
  }
  if rng.random() < 0.7:
    management["member_disclosures"] = rng.choice([None, *[_member(rng) for _ in range(4)]])
  if rng.random() < 0.6:
    management["flerarsoversikt_tkr"] = rng.random() < 0.8
  previous = {"id": "p0", "name": "2024", "period_start": "2024-01-01", "period_end": "2024-12-31"}
  liabilities = _statement(rng, compared)
  if rng.random() < 0.5:
    liabilities.append({"label": "Förlagsinsatser", "current": rng.choice([0, 5_000, None]), "previous": None, "semantic_key": "balance_sheet_forlagsinsatser"})
  data: Row = {
    "company": {
      "name": "Testbolaget AB",
      "org_number": rng.choice(["556677-8899", "5566778899", "165566778899", "x"]),
      "entity_type": rng.choice(["aktiebolag", "aktiebolag", "ekonomisk_forening", "enskild_firma", "ideell_forening", "okänd"]),
      "registered_office": rng.choice([None, "Stockholm"]),
    },
    "fiscal_period": {"id": "p1", "name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31"},
    "previous_period": previous if compared else None,
    "accounting_framework": framework,
    "forvaltningsberattelse": management,
    "resultatrakning": _statement(rng, compared),
    "balansrakning": {"assets": _statement(rng, compared), "equity_liabilities": liabilities},
    "noter": [{"number": i + 1, "title": f"Not om {i}", "body": _text(rng) * rng.choice([1, 1, 8])} for i in range(rng.randint(0, 9))],
    "signatures": _signatures(rng),
    "warnings": [],
    "disclosures": {},
  }
  if rng.random() < 0.7:
    facts = {"required": rng.random() < 0.6, "firm_name": rng.choice([None, "Revisionsbyrån AB"]), "opinion": rng.choice([None, *OPINIONS])}
    data["auditor_pateckning"] = rng.choice([None, facts, facts, facts])
  if rng.random() < 0.7:
    specification: Row = {"placement": rng.choice(["management_report", "separate_statement"]), "current": _equity_year(rng, "2025")}
    specification["previous"] = _equity_year(rng, "2024") if rng.random() < 0.6 else None
    if rng.random() < 0.5:
      specification["row_labels"] = "k2"
    data["equity_specification"] = specification
  if rng.random() < 0.5:
    data["equity_changes_statement"] = {"rows": [{"label": label, "amount": _amount(rng)} for label in ("Ingående", "Summa utgående")], "closing_total": 0}
  if framework == "k3":
    if rng.random() < 0.7:
      data["kassaflodesanalys"] = _cash_flow(rng)
    if rng.random() < 0.6:
      concepts = rng.sample(["Kontrollbalansrakning", "Forskning", None], k=rng.randint(0, 3))
      data["k3_forvaltningsberattelse"] = [{"concept": concept, "heading": f"Rubrik {concept}", "text": _text(rng)} for concept in concepts]
    if rng.random() < 0.6:
      data["k3_release"] = rng.choice(["review_draft", "final"])
  return data


def _member(rng: random.Random) -> Row:
  return {
    "member_count_change": rng.choice([None, "  ", " Fem nya medlemmar "]),
    "insatser_repayable_next_year": rng.choice([None, 0, 12_500]),
    "forlagsinsatser_dividend_right": rng.choice([None, "Tre procent"]),
    "forlagsinsatser_redeemable_two_years": rng.choice([None, 0, 7_000.5]),
  }


def arsredovisning_pdf() -> Cases:
  rng = random.Random(1)
  cases: Cases = []
  for _ in range(150):
    props: Row = {"data": _report(rng)}
    mode = rng.choice([None, "draft", "signing", "signing", "e_signing"])
    if mode:
      props["mode"] = mode
    cases.append([props])
  return cases


def _day(rng: random.Random, first: str, last: str) -> str:
  start = date.fromisoformat(first)
  return (start + timedelta(rng.randint(0, max(0, (date.fromisoformat(last) - start).days)))).isoformat()


def _plan_day(rng: random.Random, first: str, last: str) -> str:
  day = date.fromisoformat(_day(rng, first, last))
  return rng.choice([day, day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1]), day.replace(month=1, day=1)]).isoformat()


def _periods(rng: random.Random) -> list[Row]:
  """Consecutive fiscal years to 2025 or 2026, the first of them sometimes short or long, sometimes with a gap."""
  first_year = rng.randint(2020, 2025)
  start = rng.choice([date(first_year, 1, 1), date(first_year, 7, 1), date(first_year - 1, 10, 14)])
  year_end = rng.choice([(12, 31), (12, 31), (4, 30)])
  periods: list[Row] = []
  while start.year <= 2025:
    end = date(start.year if (start.month, start.day) <= year_end else start.year + 1, *year_end)
    if not periods and rng.random() < 0.3:
      end = date(end.year + 1, *year_end) if (end - start).days < 180 else end
    periods.append({"id": f"fp{len(periods)}", "period_start": start.isoformat(), "period_end": end.isoformat()})
    start = end + timedelta(1)
  if len(periods) > 2 and rng.random() < 0.1:
    del periods[1]
  return periods


def _component(rng: random.Random, index: int, acquired: str, registered: bool) -> Row:
  component: Row = {"name": rng.choice(["Tak", " Stomme ", "Mark"]), "cost": round(rng.uniform(1_000, 200_000), rng.choice([0, 2]))}
  component["useful_life_months"] = rng.choice([None, 12, 36, 120, 600])
  opening = rng.random() < 0.3
  component["salvage_value"] = rng.choice([0, 500.5])
  component["opening_accumulated_depreciation"] = round(rng.uniform(0, 5_000), 2) if opening else 0
  component["opening_depreciation_date"] = _plan_day(rng, acquired, "2025-12-31") if opening else None
  start = rng.choice([None, _plan_day(rng, acquired, "2025-12-31")])
  if registered:
    dates = {"acquisition_date": acquired, "depreciation_start_date": start, "derecognised_at": rng.choice([None, None, "2025-06-30"])}
    return component | dates | {"id": f"c{index}", "asset_id": "a", "sort_order": rng.randint(0, 2), "created_at": f"2025-01-0{index + 1}T00:00:00Z"}
  if rng.random() < 0.7:
    component["component_id"] = f"c{index}"
  if rng.random() < 0.5:
    component["depreciation_start_date"] = start
  if rng.random() < 0.2:
    component["name"] = "  "
  return component


def _asset(rng: random.Random, key: str) -> Row:
  acquired = _plan_day(rng, "2010-01-01", "2026-06-30") if rng.random() < 0.3 else _plan_day(rng, "2020-01-01", "2026-06-30")
  asset: Row = {
    "id": key,
    "name": key,
    "category": "equipment",
    "acquisition_date": acquired,
    "acquisition_cost": rng.choice([146_000, 0, round(rng.uniform(500, 500_000), 2)]),
    "salvage_value": rng.choice([0, 0, 1_000]),
    "useful_life_months": rng.choice([12, 36, 60, 61, 120, 400]),
    "disposed_at": _day(rng, acquired, "2026-12-31") if rng.random() < 0.3 else None,
    "k3_components": None,
  }
  if rng.random() < 0.3:
    asset |= {"opening_accumulated_depreciation": round(rng.uniform(0, 60_000), 2), "opening_depreciation_date": _plan_day(rng, acquired, "2026-12-31")}
  if rng.random() < 0.3:
    asset["k3_components"] = [_component(rng, i, acquired, False) for i in range(rng.randint(0, 3))]
    if rng.random() < 0.6:
      asset["components"] = [_component(rng, i, acquired, True) for i in range(rng.randint(0, 3))]
  return asset


def annual_depreciation() -> Cases:
  rng = random.Random(2)
  cases: Cases = []
  while len(cases) < 1_500:
    asset, periods = _asset(rng, "a"), _periods(rng)
    index = rng.randrange(len(periods))
    window = {"period_start": periods[index]["period_start"], "period_end": periods[index]["period_end"]}
    prior: object = rng.choice([0, round(rng.uniform(0, 150_000), 2)])
    if rng.random() < 0.6:
      # What the plan gives on a whole history for a machine of 60 months, or amounts that do not follow it.
      asset |= {"acquisition_date": _plan_day(rng, str(periods[0]["period_start"]), str(periods[0]["period_end"])), "disposed_at": None}
      charge = rng.choice([29_200, round(rng.uniform(100, 40_000), 2)])
      prior = [{"period_start": p["period_start"], "period_end": p["period_end"], "amount": charge} for p in periods[:index]]
      rng.shuffle(prior)
    cases.append([asset, window, prior])
  # A plan followed to the krona, then changed: 146 000 kr over 60 months from 2020-01-01.
  years = [{"period_start": f"{y}-01-01", "period_end": f"{y}-12-31", "amount": 29_200} for y in range(2020, 2025)]
  for life in (24, 36, 48, 60, 61, 72, 120):
    for salvage in (0, 1_000):
      for index in range(1, 5):
        asset = {"acquisition_date": "2020-01-01", "acquisition_cost": 146_000, "salvage_value": salvage, "useful_life_months": life, "disposed_at": None}
        cases.append([asset, {"period_start": years[index]["period_start"], "period_end": years[index]["period_end"]}, years[:index]])
  return cases


def component_depreciation() -> Cases:
  rng = random.Random(3)
  cases: Cases = []
  for _ in range(600):
    asset, periods = _asset(rng, "a"), _periods(rng)
    acquired = str(asset["acquisition_date"])
    asset["components"] = [_component(rng, i, acquired, True) for i in range(rng.randint(1, 3))]
    cases.append([asset, rng.choice(periods)])
  return cases


def asset_note_figures() -> Cases:
  rng = random.Random(4)
  cases: Cases = []
  for _ in range(500):
    periods = _periods(rng)
    assets = [_asset(rng, f"a{i}") for i in range(rng.randint(1, 4))]
    schedules = [
      {
        "asset_id": a["id"],
        "fiscal_period_id": p["id"],
        "planned_depreciation": round(rng.uniform(0, 30_000), 2),
        "journal_entry_id": rng.choice(["je", "je", None]),
      }
      for a in assets
      for p in [*periods, {"id": "unknown"}]
      if rng.random() < 0.4
    ]
    splits = [
      {
        "asset_id": a["id"],
        "split_date": rng.choice(periods)["period_start"],
        "original_cost": round(rng.uniform(1_000, 200_000), 2),
        "original_opening": opening,
        "original_opening_date": a["acquisition_date"] if opening else None,
        "original_salvage": rng.choice([0, 100]),
      }
      for a in assets
      if rng.random() < 0.3
      for opening in [rng.choice([0, 2_000.5])]
    ]
    current = rng.choice(periods)["id"] if rng.random() < 0.98 else "missing"
    params = {"assets": assets, "postedSchedules": schedules, "fiscalPeriods": periods, "currentPeriodId": current, "transitionSplits": splits}
    cases.append([params])
  return cases


def signature_date() -> Cases:
  return [[value] for value in [None, "", *INSTANTS, "2026-03-02T11:00:00.000", "20 feb 2026", "2026-13-01T00:00:00Z", "igår kväll klockan"]]


def round_thousands() -> Cases:
  rng = random.Random(5)
  edges = [0, 499, 499.49, 499.5, 500, 1_499, 1_500, 2_650_500, 999_499.5, 123_456_789_500]
  return [[sign * edge] for edge in edges for sign in (1, -1)] + [[_amount(rng)] for _ in range(200)]


def pateckning_mening() -> Cases:
  return [[opinion, count, firm] for opinion in [None, *OPINIONS] for count in (0, 1, 2) for firm in (False, True)]


def _slot(rng: random.Random) -> Row:
  slot: Row = {"role": rng.choice([*AUDITORS, *AUDITORS, "Styrelseledamot"]), "signed_at": rng.choice([None, *INSTANTS])}
  if rng.random() < 0.6:
    slot |= {"pateckning_opinion": rng.choice([None, *OPINIONS]), "pateckning_firm_name": rng.choice([None, " ", " Byrån AB "])}
  return slot


def _profile(rng: random.Random) -> Row:
  facts = {"auditor_firm_name": rng.choice([None, " ", " Byrån AB "]), "auditor_opinion": rng.choice([None, *OPINIONS])}
  return {"auditor_report_required": rng.choice([None, False, True]), **facts}


def version_pateckning_facts() -> Cases:
  rng = random.Random(6)
  return [[[_slot(rng) for _ in range(rng.randint(0, 3))], rng.choice([None, _profile(rng), _profile(rng)])] for _ in range(200)]


def build_revisorspateckning() -> Cases:
  rng = random.Random(7)
  names = ["Rita Revisor", "Rita", " Anna  Maria Berg ", "  "]
  return [[[_slot(rng) | {"signer_name": rng.choice(names)} for _ in range(rng.randint(0, 3))], _profile(rng)] for _ in range(200)]


ASSETS = "src/lib/bokslut/assets/"
PATECKNING = "src/lib/bokslut/ixbrl/revisorspateckning.ts"
FIXTURES = [
  (str(HERE / "closing_annual_report_pdf_oracle.ts"), "arsredovisningPdf", arsredovisning_pdf),
  ("src/lib/bokslut/arsredovisning/asset-note-figures.ts", "computeAssetNoteFigures", asset_note_figures),
  (ASSETS + "depreciation-engine.ts", "computeAnnualDepreciation", annual_depreciation),
  (ASSETS + "component-depreciation.ts", "computeComponentDepreciation", component_depreciation),
  ("src/lib/bokslut/arsredovisning/signature-pages.ts", "signatureDate", signature_date),
  ("src/lib/bokslut/ixbrl/thousand-kronor.ts", "roundThousands", round_thousands),
  (PATECKNING, "pateckningMening", pateckning_mening),
  (PATECKNING, "versionPateckningFacts", version_pateckning_facts),
  (PATECKNING, "buildRevisorspateckning", build_revisorspateckning),
]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    for module, export, cases in FIXTURES:
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{cases.__name__}.expected.json.gz")]
      if not module.endswith("_pdf_oracle.ts"):
        # The engine reaches server-only modules; react-pdf needs the ordinary React.
        command += ["--conditions", "react-server"]
      subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
