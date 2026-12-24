"""Record the closing.api.02 (part 1) fixture from Accounted (PLAN §6.2): the whole årsredovisning of random books.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api02.py   # writes build_report and disclosure_matrix.expected.json.gz

closing_build_data_oracle.ts runs build-data.ts#buildArsredovisningReport and, for K3, the disclosure matrix over the
facts it hands on -> build_arsredovisning_report, evaluate_disclosures. That covers the modules only the report reaches: the
K2 mapping, the statement rows, the K3 presentation, the equity specification, the notes, the opening amounts dated inside
the year, the disposition text and the disclosure facts.

One to five räkenskapsår, whole, broken and with gaps, closed or not, some without a trial balance; aktiebolag, föreningar
and other forms under both frameworks; result, balance and equity accounts of every post with öre and either sign; verifikat
that explain the equity and the write-down accounts, or nearly; a register with components, transition splits, opening
amounts and value adjustments; the narrative's fields present, blank and absent.
"""

import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"
CASES = 90

type Row = dict[str, object]

FIXED = {
  "1010": "Utvecklingsutgifter",
  "1019": "Ackumulerade avskrivningar på balanserade utgifter",
  "1030": "Patent",
  "1070": "Goodwill",
  "1110": "Byggnader",
  "1118": "Ackumulerade nedskrivningar på byggnader och mark",
  "1119": "Ackumulerade avskrivningar på byggnader",
  "1130": "Mark",
  "1158": "Ackumulerade nedskrivningar på markanläggningar",
  "1180": "Pågående nyanläggningar",
  "1210": "Maskiner",
  "1217": "Finansiellt leasade maskiner",
  "1219": "Ackumulerade avskrivningar på maskiner",
  "1220": "Inventarier",
  "1228": "Ackumulerade nedskrivningar på inventarier",
  "1229": "Ackumulerade avskrivningar på inventarier",
  "1240": "Bilar",
  "1249": "Ackumulerade avskrivningar på bilar",
}
FINANCIAL = {
  "1310": "Andelar i koncernföretag",
  "1318": "Ackumulerade nedskrivningar av andelar i koncernföretag",
  "1330": "Andelar i intresseföretag",
  "1350": "Andelar",
  "1360": "Lån till delägare",
  "1370": "Uppskjuten skattefordran",
  "1380": "Andra långfristiga fordringar",
}
CURRENT = {
  "1410": "Lager",
  "1460": "Varor",
  "1470": "Pågående arbeten",
  "1510": "Kundfordringar",
  "1620": "Upparbetad men ej fakturerad intäkt",
  "1630": "Skattekonto",
  "1640": "Skattefordran",
  "1650": "Momsfordran",
  "1685": "Fordran hos aktieägare",
  "1690": "Ej inbetalt aktiekapital",
  "1710": "Förutbetalda hyror",
  "1790": "Övriga förutbetalda kostnader",
  "1810": "Andelar i börsnoterade företag",
  "1920": "Plusgiro",
  "1930": "Företagskonto",
  "1980": "Valutakonto",
}
EQUITY = {
  "2081": "Aktiekapital",
  "2082": "Ej registrerat aktiekapital",
  "2083": "Medlemsinsatser",
  "2084": "Förlagsinsatser",
  "2085": "Uppskrivningsfond",
  "2086": "Reservfond",
  "2089": "Fond för utvecklingsutgifter",
  "2091": "Balanserad vinst",
  "2093": "Aktieägartillskott",
  "2097": "Överkursfond",
  "2098": "Vinst föregående år",
}
LIABILITIES = {
  "2110": "Periodiseringsfond",
  "2150": "Ackumulerade överavskrivningar",
  "2220": "Avsättningar för garantier",
  "2240": "Avsättningar för uppskjutna skatter",
  "2310": "Obligationslån",
  "2330": "Checkräkningskredit",
  "2350": "Banklån",
  "2390": "Övriga långfristiga skulder",
  "2410": "Kortfristig del av banklån",
  "2420": "Förskott från kunder",
  "2440": "Leverantörsskulder",
  "2510": "Skatteskulder",
  "2512": "Beräknad inkomstskatt",
  "2518": "Betald F-skatt",
  "2610": "Utgående moms",
  "2641": "Ingående moms",
  "2650": "Momsredovisning",
  "2710": "Personalskatt",
  "2890": "Övriga kortfristiga skulder",
  "2893": "Skuld till aktieägare",
  "2898": "Beslutad utdelning",
  "2920": "Upplupna semesterlöner",
  "2990": "Upplupna kostnader",
}
RESULT = {
  "3001": "Försäljning",
  "3740": "Öresavrundning",
  "3910": "Hyresintäkter",
  "3970": "Vinst vid avyttring",
  "3980": "Erhållna bidrag",
  "4010": "Inköp",
  "4900": "Förändring av lager",
  "4970": "Förändring av pågående arbeten",
  "5010": "Lokalhyra",
  "6550": "Konsultarvoden",
  "7010": "Löner",
  "7210": "Löner till tjänstemän",
  "7510": "Arbetsgivaravgifter",
  "7720": "Nedskrivningar av byggnader och mark",
  "7770": "Återföring av nedskrivningar",
  "7820": "Avskrivningar på byggnader",
  "7832": "Avskrivningar på inventarier",
  "7970": "Förlust vid avyttring",
  "8010": "Utdelning på andelar",
  "8210": "Utdelning på andelar i andra företag",
  "8310": "Ränteintäkter",
  "8410": "Räntekostnader",
  "8811": "Avsättning till periodiseringsfond",
  "8820": "Mottagna koncernbidrag",
  "8850": "Förändring av överavskrivningar",
  "8910": "Skatt",
  "8940": "Uppskjuten skatt",
}
CREDIT_SIDE = ("3", "2", "80", "82", "83", "882")
CONTRA = ("1019", "1118", "1119", "1158", "1219", "1228", "1229", "1249", "1318")
SOURCES = ["manual", "manual", "system", "result_appropriation", "year_end", "import", "opening_balance"]
TEXTS = [None, None, "", "  ", "Egen text.", " Rad ett\nRad två "]
CATEGORIES = [
  ("immaterial", "1010", "1019", "7810"),
  ("immaterial", "1070", "1079", "7816"),
  ("building", "1110", "1119", "7820"),
  ("land", "1130", "1118", "7820"),
  ("machinery", "1210", "1219", "7831"),
  ("equipment", "1220", "1229", "7832"),
  ("vehicle", "1240", "1249", "7834"),
  ("computer", "1250", "1259", "7835"),
]
POSTS = ["ByggnaderMark", "MaskinerAndraTekniskaAnlaggningar", "InventarierVerktygInstallationer", "Goodwill"]
STATED = ["cost.omrakningsdifferenser", "depreciation.omrakningsdifferenser", "impairment.fusion", "impairment.forsaljningar"]
STATED += ["impairment.omklassificeringar", "impairment.omrakningsdifferenser"]
KINDS = ["rattelse_av_fel", "utdelning", "aktieagartillskott", "aterbetalt_tillskott", "nyemission", "fondemission", "ovrigt", "arets_resultat", "nonsense"]
REQUIREMENTS = """fb.verksamhet fb.vasentliga_handelser fb.externa_faktorer fb.speciella_omstandigheter fb.agare fb.agarstruktur fb.fortlevnad
fb.kontrollbalans fb.egna_aktier pr.ramverk pr.intakter_uppdrag pr.varulager pr.utveckling pr.goodwill pr.bidrag pr.valuta pr.anlaggningar
pr.ovriga_principer not.avvikelser not.principbyte not.rattelse not.jamforelsetal not.exceptionella_poster not.arrangemang not.lan_ledande
not.koncernataganden not.eventualforpliktelser_k3 not.stallda_sakerheter_k3 not.handelser_efter_balansdagen not.uppskrivningsfond
not.verkligt_varde not.narstaende_publikt not.finansiella_anlaggningstillgangar not.forsta_k3_aret not.mtf_prospekt""".split()


def _uuid(rng: random.Random) -> str:
  """Short of digits, which keeps the fixture small; the ids of one set of books do not collide."""
  return f"00000000-0000-4000-8000-{rng.getrandbits(40):012x}"


def _amount(rng: random.Random, high: int = 400_000) -> float:
  return rng.choice([rng.randint(1, high), round(rng.uniform(1, high), 2), rng.randint(1, 40) * 5_000])


def _day(rng: random.Random, first: str, last: str) -> str:
  start = date.fromisoformat(first)
  return (start + timedelta(rng.randint(0, max(0, (date.fromisoformat(last) - start).days)))).isoformat()


def _years(rng: random.Random) -> list[Row]:
  """Consecutive years ending in 2025, the first sometimes short, sometimes one missing in between."""
  start_month = rng.choice([1, 1, 1, 7, 9])
  years: list[Row] = []
  for number in range(rng.randint(1, 5)):
    start = date(2025 - number if start_month == 1 else 2024 - number, start_month, 1)
    end = date(start.year + 1, start_month, 1) - timedelta(1)
    years.insert(0, {"period_start": start.isoformat(), "period_end": end.isoformat(), "name": str(end.year)})
  if rng.random() < 0.2:
    years[0]["period_start"] = _day(rng, str(years[0]["period_start"]), str(years[0]["period_end"]))
  if len(years) > 2 and rng.random() < 0.1:
    del years[rng.randint(1, len(years) - 2)]
  linked = rng.random() < 0.7
  for index, year in enumerate(years):
    year["id"] = _uuid(rng)
    year["previous_period_id"] = years[index - 1]["id"] if index and linked else None
    year["is_closed"] = rng.random() < 0.6
    year["closing_entry_id"] = _uuid(rng) if rng.random() < 0.5 else None
    year["opening_balance_entry_id"] = None
    year["locked_at"] = None
  return years


def _entry(rng: random.Random, day: str, lines: list[tuple[str, float]], **fields: object) -> Row:
  """A verifikat; an amount above zero is a debit."""
  return {
    "id": _uuid(rng),
    "voucher_series": rng.choice(["A", "B"]),
    "voucher_number": rng.randint(1, 400),
    "entry_date": day,
    "description": rng.choice([None, "Verifikat", "Utdelning enligt stämma"]),
    "status": "posted",
    "source_type": rng.choice(SOURCES),
    "source_id": None,
    "reverses_id": None,
    "correction_of_id": None,
    "lines": [{"id": _uuid(rng), "account_number": account, "debit_amount": max(amount, 0), "credit_amount": max(-amount, 0)} for account, amount in lines],
    **fields,
  }


def _year_entries(rng: random.Random, year: Row) -> list[Row]:
  """Verifikat on the equity accounts and on the accounts of accumulated nedskrivningar."""
  entries: list[Row] = []
  equity = ["2081", "2085", "2086", "2091", "2093", "2097", "2098", "2099", "2083"]
  others = ["1930", "2898", "2110", "8999", "1220", "2091", "2099", "2098"]
  for _ in range(rng.choice([0, 0, 1, 2, 3, 5])):
    amount = _amount(rng)
    day = _day(rng, str(year["period_start"]), str(year["period_end"]))
    if rng.random() < 0.25:
      lines = [(rng.choice(["1118", "1158", "1228"]), -amount), (rng.choice(["7720", "1158", "1228"]), amount)]
    else:
      debit, credit = rng.choice(equity), rng.choice(others)
      lines = [(debit, amount), (credit, -amount)] if rng.random() < 0.5 else [(debit, -amount), (credit, amount)]
      if rng.random() < 0.2:
        part = round(amount / 3, 2)
        account, held = lines[1]
        lines[1:] = [(account, round(held - part if held > 0 else held + part, 2)), (rng.choice(equity), part if held > 0 else -part)]
    entry = _entry(rng, day, lines)
    entries.append(entry)
    if rng.random() < 0.2:
      entry["status"] = "reversed"
      storno_day = _day(rng, day, str(year["period_end"]))
      entries.append(_entry(rng, storno_day, [(a, -m) for a, m in lines], source_type="storno", reverses_id=entry["id"]))
  if rng.random() < 0.5:
    entries.append(_entry(rng, str(year["period_start"]), [("2099", 40_000), ("2091", -40_000)], source_type="result_appropriation"))
  if rng.random() < 0.3:
    year["opening_balance_entry_id"] = _uuid(rng)
    opening = _entry(rng, str(year["period_start"]), [("1930", 90_000), ("2081", -90_000)], source_type="opening_balance")
    entries.append(opening | {"id": year["opening_balance_entry_id"]})
  return entries


def _pick(rng: random.Random, accounts: dict[str, str], share: float) -> dict[str, str]:
  return {account: name for account, name in accounts.items() if rng.random() < share}


def _tb_row(account: str, name: str, opening: float, debit: float, credit: float) -> Row:
  closing = round(opening + debit - credit, 2)
  return {
    "account_number": account,
    "account_name": name,
    "account_class": int(account[0]),
    "opening_debit": max(opening, 0),
    "opening_credit": max(-opening, 0),
    "period_debit": round(debit, 2),
    "period_credit": round(credit, 2),
    "closing_debit": max(closing, 0),
    "closing_credit": max(-closing, 0),
  }


def _trial_balances(rng: random.Random, year: Row, entries: list[Row], opening: dict[str, float], assets: list[Row]) -> tuple[Row, dict[str, float]]:
  """The year's trial balance with and without its closing entry, and what the next year opens with."""
  share = rng.choice([0.1, 0.3, 0.6])
  names = {**_pick(rng, FIXED, share), **_pick(rng, FINANCIAL, share / 2), **_pick(rng, CURRENT, share), **_pick(rng, LIABILITIES, share)}
  names |= {**_pick(rng, EQUITY, 0.2), **_pick(rng, RESULT, share), "1930": "Företagskonto", "2081": "Aktiekapital"}
  every = {**FIXED, **FINANCIAL, **CURRENT, **EQUITY, **LIABILITIES, **RESULT, "2099": "Årets resultat"}
  movement: dict[str, list[float]] = {}
  for account in names:
    amount = _amount(rng)
    if rng.random() < 0.06:
      amount = -amount
    credit = account.startswith(CREDIT_SIDE) or account in CONTRA
    if account.startswith("208") and rng.random() < 0.8:
      continue
    movement[account] = [0 if credit else amount, amount if credit else 0]
  for asset in assets:
    if str(asset["acquisition_date"]) <= str(year["period_end"]) and rng.random() < 0.6 and str(asset["bas_asset_account"]) not in opening:
      movement[str(asset["bas_asset_account"])] = [float(str(asset["acquisition_cost"])), 0]
  ordinary = [
    e for e in entries if str(year["period_start"]) <= str(e["entry_date"]) <= str(year["period_end"]) and e["id"] != year["opening_balance_entry_id"]
  ]
  for entry in ordinary:
    for line in entry["lines"]:  # type: ignore[attr-defined]
      if line["account_number"] == "8999" or rng.random() < 0.01:
        continue
      held = movement.setdefault(line["account_number"], [0, 0])
      held[0] += line["debit_amount"]
      held[1] += line["credit_amount"]

  def rows(moved: dict[str, list[float]]) -> list[Row]:
    accounts = sorted({*moved, *opening})
    return [
      _tb_row(a, every.get(a, f"Konto {a}"), opening.get(a, 0), *moved.get(a, [0, 0]))
      for a in accounts
      if not a.startswith(("3", "4", "5", "6", "7", "8")) or a in moved
    ]

  result = round(sum(c - d for a, (d, c) in movement.items() if a[0] in "345678"), 2)
  # The bank takes what makes the year balance, nearly always.
  if rng.random() < 0.9:
    gap = round(sum(d - c for d, c in movement.values()) + sum(opening.values()), 2)
    bank = movement.setdefault("1930", [0, 0])
    bank[1 if gap > 0 else 0] += abs(gap)
  pre_closing = rows(movement)
  closed = {account: list(sides) for account, sides in movement.items()}
  if rng.random() < 0.7:
    for account, (debit, credit) in movement.items():
      if account[0] in "345678":
        closed[account] = [max(debit, credit), max(debit, credit)]
    booked = closed.setdefault("2099", [0, 0])
    booked[1 if result > 0 else 0] += abs(result)
  full = rows(closed)
  close = {
    str(row["account_number"]): round(row["closing_debit"] - row["closing_credit"], 2)  # type: ignore[operator]
    for row in full
    if int(str(row["account_class"])) < 3
  }
  return {"full": full, "pre_closing": pre_closing}, {a: v for a, v in close.items() if v}


def _component(rng: random.Random, index: int, asset: Row) -> Row:
  acquired = str(asset["acquisition_date"])
  opening = rng.random() < 0.3
  return {
    "id": _uuid(rng),
    "asset_id": asset["id"],
    "name": rng.choice(["Tak", "Stomme", "Fasad"]),
    "cost": _amount(rng),
    "salvage_value": rng.choice([0, 500.5]),
    "useful_life_months": rng.choice([12, 120, 600]),
    "acquisition_date": acquired,
    "depreciation_start_date": rng.choice([None, _day(rng, acquired, "2025-12-31")]),
    "opening_accumulated_depreciation": round(rng.uniform(0, 5_000), 2) if opening else 0,
    "opening_depreciation_date": _day(rng, acquired, "2025-12-31") if opening else None,
    "derecognised_at": rng.choice([None, None, "2025-06-30"]),
    "sort_order": index,
    "created_at": f"2025-01-0{index + 1}T00:00:00Z",
  }


def _asset(rng: random.Random, years: list[Row]) -> Row:
  category, asset_account, accumulated, expense = rng.choice(CATEGORIES)
  acquired = _day(rng, "2018-01-01", "2026-02-28")
  current = years[-1]
  asset: Row = {
    "id": _uuid(rng),
    "name": "Tillgång",
    "category": category,
    "acquisition_date": acquired,
    "acquisition_cost": _amount(rng),
    "salvage_value": rng.choice([0, 0, 1_000]),
    "useful_life_months": 0 if category == "land" else rng.choice([36, 60, 61, 120, 400]),
    "depreciation_method": "linear",
    "acquisition_type": rng.choice(["purchase", "purchase", "business_acquisition", "merger", "reclassification", None]),
    "bas_asset_account": asset_account,
    "bas_accumulated_account": accumulated,
    "bas_expense_account": expense,
    "disposed_at": _day(rng, acquired, "2026-12-31") if rng.random() < 0.2 else None,
    "k3_components": None,
    "components": [],
    "value_adjustments": [],
    "opening_accumulated_depreciation": 0,
    "opening_depreciation_date": None,
  }
  if category != "land" and rng.random() < 0.3:
    inside = _day(rng, max(acquired, str(current["period_start"])), str(current["period_end"]))
    asset |= {"opening_accumulated_depreciation": _amount(rng, 60_000), "opening_depreciation_date": rng.choice([inside, _day(rng, acquired, "2025-12-31")])}
  if category == "building" and rng.random() < 0.6:
    asset["components"] = [_component(rng, i, asset) for i in range(rng.randint(1, 3))]
  if rng.random() < 0.25:
    asset["value_adjustments"] = [
      {
        "id": _uuid(rng),
        "asset_id": asset["id"],
        "component_id": None,
        "kind": rng.choice(["impairment", "impairment", "reversal"]),
        "adjustment_date": _day(rng, "2023-01-01", "2025-12-31"),
        "fiscal_period_id": current["id"],
        "amount": _amount(rng, 40_000),
        "recoverable_amount": None,
        "reason": "Värdenedgång",
        "expense_account": "7720",
        "accumulated_account": rng.choice(["1118", "1228"]),
        "journal_entry_id": _uuid(rng),
        "created_at": "2025-06-30T00:00:00Z",
        "journal_entry": {"status": rng.choice(["posted", "posted", "posted", "reversed"])},
      }
      for _ in range(rng.randint(1, 3))
    ]
  return asset


def _stated_rows(rng: random.Random) -> Row:
  if rng.random() < 0.7:
    return {}
  return {post: {row: rng.randint(-30_000, 30_000) for row in rng.sample(STATED, 2)} for post in rng.sample(POSTS, rng.randint(1, 2))}


def _answers(rng: random.Random) -> Row:
  def answer() -> Row:
    given: Row = {}
    if rng.random() < 0.7:
      given["applies"] = rng.choice([True, True, False, None])
    if rng.random() < 0.6:
      given["text"] = rng.choice(TEXTS)
    if rng.random() < 0.5:
      given["confirmed"] = rng.random() < 0.7
    if rng.random() < 0.2:
      given["choice"] = rng.choice(["tillampas", "tillampas_inte", "successiv", "fifo", "aktiveringsmodellen", "x"])
    return given

  return {requirement: answer() for requirement in REQUIREMENTS if rng.random() < 0.5}


def _narrative(rng: random.Random, year: Row, entries: list[Row]) -> Row:
  def text() -> object:
    return rng.choice(TEXTS)

  end = date.fromisoformat(str(year["period_end"]))
  overrides = {str(entry["id"]): rng.choice(KINDS) for entry in entries if rng.random() < 0.2}
  note_overrides = {key: "Egen nottext." for key in ("redovisningsprinciper", "vasentliga_handelser_efter_balansdagen", "okänd") if rng.random() < 0.3}
  confirmed = {
    f"{field}_confirmed": rng.random() < 0.5
    for field in ("long_term_debt_over_five_years", "securities_pledged", "contingent_liabilities", "parent_company", "kassaflodesanalys_omission")
  }
  return {
    "fiscal_period_id": year["id"],
    "description": text(),
    "important_events": text(),
    "resultatdisposition": text(),
    "proposed_dividend": rng.choice([None, 0, 25_000, 1_250.5]),
    "agm_date": rng.choice([None, (end + timedelta(rng.randint(-20, 260))).isoformat()]),
    "agm_disposition_outcome": rng.choice([None, "proposal_approved"]),
    "agm_disposition_decision": text(),
    "flerarsoversikt_tkr": rng.random() < 0.3,
    "long_term_debt_over_five_years": rng.choice([None, 0, 120_000]),
    "securities_pledged": text(),
    "contingent_liabilities": text(),
    "parent_company_name": rng.choice([None, "", "Moderbolaget AB"]),
    "parent_company_org_number": rng.choice([None, "556000-0000"]),
    "parent_company_city": rng.choice([None, "Umeå"]),
    "medelantal_anstallda_override": rng.choice([None, None, 0, 3, 2.5]),
    "member_count_change": text(),
    "insatser_repayable_next_year": rng.choice([None, 0, 1_500]),
    "forlagsinsatser_dividend_right": text(),
    "forlagsinsatser_redeemable_two_years": rng.choice([None, 2_000]),
    "note_overrides": note_overrides,
    "disclosure_answers": _answers(rng),
    "equity_movement_overrides": overrides,
    "equity_statement_separate": rng.random() < 0.3,
    "omit_kassaflodesanalys": rng.random() < 0.3,
    "fixed_asset_note_rows": _stated_rows(rng),
    **confirmed,
  }


def _cash_flow(rng: random.Random, year: Row) -> object:
  if rng.random() < 0.2:
    return rng.choice([None, "tax"])
  return {
    "fiscal_period_id": year["id"],
    "period_start": year["period_start"],
    "period_end": year["period_end"],
    "lopande": {"resultat_efter_finansiella_poster": 300_000, "total": 300_000},
    "investerings": {"total": 0},
    "finansierings": {"total": 0},
    "total_cash_flow": 300_000,
    "unclassified_accounts": rng.choice([[], ["2510"]]),
    "reconciliation": {"is_reconciled": rng.random() < 0.8},
  }


def _registers(rng: random.Random) -> object:
  if rng.random() < 0.6:
    return None
  parent = {"name": "Ägarbolaget AB", "org_number": rng.choice([None, "559000-0000"]), "city": rng.choice([None, "Stockholm"])}
  return {
    "securities_pledged": rng.choice([None, "Företagsinteckningar 500 000 kr."]),
    "contingent_liabilities": rng.choice([None, "Borgensförbindelser 300 000 kr."]),
    "parent_company": rng.choice([None, parent]),
  }


def _employees(rng: random.Random) -> list[Row]:
  return [
    {
      "employment_start": _day(rng, "2020-01-01", "2026-03-01"),
      "employment_end": rng.choice([None, None, _day(rng, "2025-01-01", "2026-03-01")]),
      "employment_degree": rng.choice([100, 100, 50, 37.5]),
    }
    for _ in range(rng.choice([0, 0, 1, 2, 6]))
  ]


def books(rng: random.Random) -> Row:
  years = _years(rng)
  current = years[-1] if rng.random() < 0.9 else rng.choice(years)
  assets = [_asset(rng, [year for year in years if year["period_end"] <= current["period_end"]]) for _ in range(rng.choice([0, 0, 1, 2, 4]))]  # type: ignore[operator]
  entries = [entry for year in years for entry in _year_entries(rng, year)]
  opening: dict[str, float] = {}
  trial_balances: Row = {}
  for year in years:
    pair, opening = _trial_balances(rng, year, entries, opening, assets)
    if year is not current and rng.random() < 0.08:
      pair = rng.choice([None, {"full": [], "pre_closing": []}])  # type: ignore[assignment]
    trial_balances[str(year["id"])] = pair
  form = rng.choice(["aktiebolag"] * 6 + ["ekonomisk_forening", "ekonomisk_forening", "ideell_forening", None])
  framework = rng.choice(["k2", "k3"])
  frameworks: list[Row] = [
    {
      "fiscal_period_id": year["id"],
      "framework": framework if year is current else rng.choice(["k2", "k3"]),
      "source": rng.choice(["election", "company_default"]),
      "previous_framework": None,
      "change_reason": rng.choice([None, "Verksamheten har minskat."]),
      "previously_applied_k2": None,
      "special_reasons_confirmed": None,
      "stated_previous_year_framework": rng.choice([None, "k2"]),
      "decided_at": None,
    }
    for year in years
    if year is current or rng.random() < 0.5
  ]
  schedules = [
    {
      "asset_id": asset["id"],
      "fiscal_period_id": year["id"],
      "planned_depreciation": _amount(rng, 40_000),
      "journal_entry_id": rng.choice(["je", "je", None]),
    }
    for asset in assets
    for year in years
    if rng.random() < 0.5
  ]
  splits = [
    {
      "asset_id": asset["id"],
      "split_date": rng.choice(years)["period_start"],
      "original_cost": _amount(rng),
      "original_opening": 0,
      "original_opening_date": None,
      "original_salvage": 0,
    }
    for asset in assets
    if asset["components"] and rng.random() < 0.4
  ]
  shares = rng.choice([(None, None), (25_000, 500), (50_000, 1_000), (25_000, 300), (100_000.5, 7)])
  settings: Row = {
    "company_name": rng.choice(["Testbolaget AB", "Testbolaget AB", None]),
    "org_number": rng.choice(["556677-8899", None]),
    "registered_office": rng.choice(["Sundsvall", " Umeå ", "  ", None]),
    "entity_type": form,
    "aktiekapital": shares[0],
    "antal_aktier": shares[1],
  }
  narratives = [
    _narrative(rng, year, [e for e in entries if str(year["period_start"]) <= str(e["entry_date"]) <= str(year["period_end"])])
    for year in years
    if rng.random() < 0.7
  ]
  overrides = {field: "Anropets text." for field in ("description", "important_events", "resultatdisposition") if rng.random() < 0.1}
  return {
    "fiscal_period_id": current["id"],
    "overrides": overrides | ({"kontrollbalans_required": True} if rng.random() < 0.1 else {}),
    "tables": {
      "fiscal_periods": years,
      "company_settings": [settings],
      "companies": [{"entity_type": form, "accounting_framework": framework}],
      "fiscal_period_frameworks": frameworks,
      "arsredovisning_narratives": narratives,
      "employees": _employees(rng),
      "depreciation_schedules": schedules,
      "asset_transition_splits": splits,
      "sie_imports": [],
    },
    "trial_balances": trial_balances,
    "entries": entries,
    "cash_flow": _cash_flow(rng, current),
    "assets": assets,
    "register_texts": _registers(rng),
    "size": rng.choice(["smaller", "smaller", "larger"]),
    "public_company": rng.choice([True, False, None]),
    "first_year": rng.choice(["not_first", "new_company", "after_k2", "unknown"]),
  }


def build_report() -> list[list[object]]:
  rng = random.Random(2)
  return [[books(rng)] for _ in range(CASES)]


def disclosure_matrix() -> list[list[object]]:
  """Nothing in the books and no answers, which gives every requirement's own texts."""
  tax = {"liability": 0, "asset": 0, "expense": 0}
  numbers = dict.fromkeys(("goodwill", "capitalizedDevelopment", "inventory", "contractsInProgress", "shareholderLoans"), 0)
  flags = ["ownShares", "buildingAssets", "componentAssets", "financialFixedAssets", "fixedAssetsInLedger", "fixedAssetNoteFromRegister"]
  flags += ["fairValueReserve", "revaluationReserveChanged", "equityBelowHalfShareCapital", "publicCompany"]
  facts = {**numbers, **dict.fromkeys(flags, False), "deferredTaxInBooks": tax, "equityKinds": [], "equityUnclassified": [], "developmentModel": None}
  return [[size, facts] for size in ("smaller", "larger")]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in (("buildReport", build_report), ("disclosureMatrix", disclosure_matrix)):
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_build_data_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
