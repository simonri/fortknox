"""Records the VAT close check (reports.api.14) against Node (reports_vat_close_check_oracle.ts):

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_vat_close_check.py   # writes vat_close_check, vat_period_args, vat_settlement_drift
                                                                        # and voucher_label_order.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261229)

BOXES = "05 06 07 08 10 11 12 20 21 22 23 24 30 31 32 35 36 37 38 39 40 41 42 48 49 50 60 61 62".split()
OUTPUT = ("10", "11", "12", "30", "31", "32", "60", "61", "62")
RATES = {"r25": 0.25, "r12": 0.12, "r6": 0.06}
CODES = ["RC_BASIS_MISSING", "RC_OUTPUT_MISSING", "RC_INPUT_VAT_MISMATCH", "TAXABLE_SALES_WITHOUT_OUTPUT", "SALES_OUTPUT_VAT_SHORTFALL"]
CODES += ["REVENUE_ACCOUNT_WITHOUT_RUTA", "VAT_ACCOUNT_WITHOUT_RUTA", "IMPORT_OUTPUT_WITHOUT_BASE", "LEGACY_KONTANTMETOD_VANDNING"]


SERIES = ["2", "10", "02", "A2", "A10", "A", "a", "AA", "B", "Å", "Ä", "Ö", "å", "V", "W", "É", "E", "A-2", "A 10", "LÖN", "Lev", "2B", ""]


def maybe(chance: float) -> bool:
  return rng.random() < chance


def ore(top: int) -> float:
  return rng.choice([rng.randint(1, top * 100) / 100, float(rng.randint(1, top))])


def rutor() -> tuple[dict[str, float], dict[str, float]]:
  """A period's rutor and its reverse-charge basis per momssats: consistent pairs with some sides moved, dropped or negative."""
  r = dict.fromkeys(BOXES, 0.0)
  size = rng.choice([3, 5_000, 400_000, 2_000_000])
  basis = dict.fromkeys(RATES, 0.0)
  if maybe(0.8):
    for box, rate in (("10", 0.25), ("11", 0.12), ("12", 0.06)):
      if maybe(0.5):
        base = ore(size) * rng.choice([1, 1, 1, 1, 1, -1])
        r["05"] = round(r["05"] + (0 if maybe(0.05) else base), 2)
        r[box] = 0.0 if maybe(0.05) else round(base * rate, 2)
  if maybe(0.45):
    for box, rate_name in (("30", "r25"), ("31", "r12"), ("32", "r6")):
      if maybe(0.5):
        base = ore(size) * rng.choice([1, 1, 1, 1, -1])
        r[box] = 0.0 if maybe(0.1) else round(base * RATES[rate_name], 2)
        if maybe(0.75):
          purchases = rng.choice(["20", "21", "22", "23", "24"])
          r[purchases] = round(r[purchases] + base, 2)
          basis[rate_name] = base if maybe(0.9) else 0.0
  if maybe(0.2):
    r["50"] = 0.0 if maybe(0.3) else ore(size)
    r["60"] = 0.0 if maybe(0.3) else round((r["50"] or ore(size)) * 0.25, 2)
  for box in ("35", "38", "39"):
    if maybe(0.2):
      r[box] = ore(size)
  if maybe(0.7):
    r["48"] = round(r["30"] + r["31"] + r["32"] + r["60"] + (ore(size) if maybe(0.6) else 0), 2)
  r["49"] = round(sum(r[box] for box in OUTPUT) - r["48"] + (3 if maybe(0.03) else 0), 2)
  return {f"ruta{box}": value for box, value in r.items()}, basis


def period() -> dict[str, Any]:
  kind, year = rng.choice(["monthly", "quarterly", "yearly"]), rng.randint(2024, 2027)
  if kind == "yearly":
    end_month = rng.choice([12, 12, 12, 4, 6, 8])
    end = (date(year, end_month, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    start = date(year if end_month == 12 else year - 1, end_month % 12 + 1, 1)
    return {"type": kind, "year": year, "period": 1, "start": start.isoformat(), "end": end.isoformat()}
  number = rng.randint(1, 12 if kind == "monthly" else 4)
  months = 1 if kind == "monthly" else 3
  first = (number - 1) * months + 1
  end = (date(year, first + months - 1, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
  return {"type": kind, "year": year, "period": number, "start": date(year, first, 1).isoformat(), "end": end.isoformat()}


def accounts(numbers: list[str]) -> list[dict[str, Any]]:
  return [{"account_number": n, "account_name": f"Konto {n}", "amount": ore(9000)} for n in rng.sample(numbers, rng.choice([0, 0, 0, 0, 1, 2, 6]))]


def reconciliation() -> dict[str, Any]:
  if maybe(0.6):
    return {"is_reconciled": True, "difference": 0, "unmatched_transaction_count": 0, "unmatched_gl_line_count": 0}
  difference = rng.choice([1, -1]) * rng.choice([ore(90), 100, 100.01, ore(50_000)])
  matched = maybe(0.6)
  return {
    "is_reconciled": maybe(0.2),
    "difference": difference,
    "unmatched_transaction_count": 0 if matched else rng.randint(0, 9),
    "unmatched_gl_line_count": rng.choice([0, 0, 1, 12]),
    **({"before_history_count": rng.choice([0, 0, 3]), "before_history_total": rng.choice([0, ore(4000)])} if maybe(0.7) else {}),
    "settled_gl_entry_count": rng.choice([0, 1, 4]),
    "unexplained_difference": rng.choice([None, 0, 0, 0.004, -0.005, difference]),
    "opening_difference": rng.choice([None, 0, 250.5, -12_000]),
    "history_start": rng.choice([None, "2026-02-14"]),
  }


def settlement(today: str) -> dict[str, Any]:
  """What the verifikat book on 2650 and 1650 the two years before today, and the ingående balans per account."""
  now = date.fromisoformat(today)
  rows = []
  floors: dict[str, dict[str, Any]] = {"asOf": {}, "cutover": {}}
  cutover = rng.choice([None, None, (now - timedelta(days=rng.randint(-5, 600))).isoformat()])
  number = 0
  for account in ("2650", "1650"):
    for _ in range(rng.choice([0, 0, 2, 4, 9])):
      number += rng.randint(1, 6)
      amount = ore(rng.choice([120, 9000, 60_000]))
      debit = maybe(0.35)
      opening = maybe(0.15)
      rows.append(
        {
          "account_number": account,
          "entry_date": (now - timedelta(days=rng.choice([148, 149, 150, rng.randint(0, 700)]))).isoformat(),
          "debit": amount if debit else 0,
          "credit": 0 if debit else amount,
          "journal_entry_id": f"e{number}",
          "voucher_label": f"{rng.choice('AAB')}-{number}",
          "opening_balance": opening,
          "cancelled": maybe(0.1),
        }
      )
    for name, day in (("asOf", today), ("cutover", cutover)):
      opened = [r for r in rows if r["account_number"] == account and r["opening_balance"] and day and r["entry_date"] <= day]
      if opened:
        last = max(r["entry_date"] for r in opened)
        floors[name][account] = {"date": last, "entryIds": [r["journal_entry_id"] for r in opened if r["entry_date"] == last]}
  rng.shuffle(rows)
  return {"rows": rows, "cutover": cutover, "floors": floors}


def one_day() -> list[Any]:
  """Verifikat of one day in the series a SIE file may name, more moved onto 2650 than the drift reaches."""
  labels = [(name, rng.choice([1, 2, 9, 10, 14, 100])) for name in rng.sample(SERIES, rng.randint(2, 8))]
  rows: list[dict[str, Any]] = [
    {"entry_date": "2025-12-31", "debit": 0, "credit": rng.randint(1, 90) * 100, "journal_entry_id": f"e{n}", "voucher_label": f"{name}-{number}" if name else str(number)}
    for n, (name, number) in enumerate(labels)
  ]
  charged = rng.randint(0, sum(row["credit"] for row in rows) // 100) * 100
  rows.append({"entry_date": "2026-02-12", "debit": charged, "credit": 0, "journal_entry_id": "charge", "voucher_label": "A-1"})
  rows = [{"account_number": "2650", **row, "opening_balance": False, "cancelled": False} for row in rows]
  return [{"rows": rows, "cutover": None, "floors": {"asOf": {}, "cutover": {}}}, "2026-10-26"]


def verifikat(n: int, when: dict[str, Any], source: str) -> dict[str, Any]:
  day = date.fromisoformat(when["start"]) + timedelta(days=rng.randint(0, 27))
  return {"id": f"je-{source}-{n}", "voucher_series": rng.choice(["A", "a", "V", None]), "voucher_number": rng.randint(1, 120), "entry_date": day.isoformat()}


def sales() -> list[dict[str, Any]]:
  found = []
  for n in range(rng.choice([0, 1, 1, 2, 3, 23])):
    sale = {"level": rng.choice(["error", "warning"]), "code": "UNATTRIBUTED_EU_SALE", "message": f"Verifikat A{n} saknar köpare."}
    found.append({**sale, "journalEntryId": f"je-{n}", "amount": ore(20_000) * rng.choice([1, 1, -1])})
  return found


def world() -> dict[str, Any]:
  when = period()
  figures, basis = rutor()
  previous, _ = rutor()
  today = date.fromisoformat(when["end"]) + timedelta(days=rng.randint(-30, 200))
  underlag = [f"u-{n}" for n in range(rng.choice([0, 0, 1, 3, 99, 100, 130, 250]))]
  own_cadence = when["type"] if maybe(0.8) else rng.choice(["monthly", "quarterly", "yearly", None])
  inputs = {a: {"debit": ore(3000) if maybe(0.4) else 0, "credit": 0} for a in ("2645", "2647")}
  if maybe(0.5):
    inputs["2645"]["debit"] = round(figures["ruta30"] + figures["ruta31"] + figures["ruta32"], 2)
  gaps = [
    {"entryId": f"je-{n}", "rcOutputAccount": rng.choice(["2614", "2624"]), "rcOutputAmount": ore(900), "missingBasisAmount": ore(3600)}
    for n in range(rng.choice([0, 0, 0, 1, 2]))
  ]
  settings = {
    "moms_period": own_cadence,
    "vat_taxable_base_over_40m": rng.choice([True, False, False, None]),
    "entity_type": rng.choice(["aktiebolag", "aktiebolag", "enskild_firma", "ideell_forening", None]),
    "fiscal_year_start_month": rng.choice([int(when["start"][5:7]), int(when["start"][5:7]), 1, 5, None]),
    "vat_has_eu_trade": rng.choice([True, False, False, None]),
    "vat_filing_method": rng.choice(["electronic", "paper", None]),
    "accounting_method": rng.choice(["accrual", "cash"]),
  }
  return {
    "declaration": {
      "period": when,
      "rutor": figures,
      "rcInputAccountTotals": inputs,
      "rcBasisByRate": basis,
      "revenueAccountsWithoutRuta": accounts(["3100", "3200", "3300", "3400", "3500", "3600"]),
      "vatAccountsWithoutRuta": accounts(["2617", "2627", "2637", "2643", "2644", "2648"]),
    },
    "periodSource": rng.choice(["fiscal_period", "calendar_fallback"]) if when["type"] == "yearly" else "calendar",
    "previousRutor": rng.choice([previous, {**previous, "ruta05": figures["ruta05"] * 4}]),
    "shaped": [{**verifikat(n, when, "shaped"), "source_type": rng.choice(["manual", "import"])} for n in range(rng.choice([0, 0, 1, 5, 22]))],
    "onNetAccount": [f"je-shaped-{n}" for n in range(0, 22, 2)],
    "tagged": [{**verifikat(n, when, "tagged"), "source_type": "vat_settlement"} for n in range(rng.choice([0, 0, 1, 2]))],
    "gaps": gaps,
    "cutoff": rng.choice(
      [
        None,
        None,
        {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": ["2025-12-31"]},
        {"incompleteYearEnds": [{"fiscal_period_id": "fp", "period_end": when["end"]}], "legacyCutoffPeriodEnds": []},
        {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": [], "unavailable": True},
      ]
    ),
    "reviewed": rng.sample(CODES, rng.choice([0, 0, 3, len(CODES)])),
    "settings": None if maybe(0.03) else settings,
    "unattested": rng.choice([0, 0, 0, 2]),
    "unbooked": rng.choice([0, 0, 0, 4]),
    "scope": {"accountNumber": rng.choice(["1930", "1940"]), "currency": "SEK", "cashAccountId": "ca-1", "includeUnassigned": True, "found": True},
    "reconciliation": reconciliation(),
    "underlag": [{"journal_entry_id": row} for row in underlag],
    "underlagTotal": len(underlag) + (rng.choice([0, 40]) if len(underlag) == 250 else 0),
    "errands": {row: rng.choice(["stripe", "own_transfer", "mail"]) for row in underlag if maybe(0.5)},
    "sales": sales(),
    "settlement": settlement(today.isoformat()),
    "today": today.isoformat(),
    "unread": [source for source in ("gaps", "reviews", "previous", "errands", "sales", "drift") if maybe(0.06)],
  }


def calm() -> dict[str, Any]:
  """A world with little in the way of the close, so that "klart" is said in all its words."""
  made = world()
  sold = rng.choice([0, 2_000, ore(300_000), -9_000])
  figures = {**dict.fromkeys(made["declaration"]["rutor"], 0.0), "ruta05": sold, "ruta10": round(sold * 0.25, 2), "ruta39": rng.choice([0, 1501.71])}
  figures["ruta48"] = rng.choice([0, 40, ore(60_000)])
  figures["ruta49"] = round(figures["ruta10"] - figures["ruta48"], 2)
  made["declaration"].update(rutor=figures, rcInputAccountTotals={}, rcBasisByRate={"r25": 0, "r12": 0, "r6": 0})
  made["settings"] = {**(made["settings"] or {}), "moms_period": made["declaration"]["period"]["type"] if maybe(0.8) else "monthly"}
  made["settings"].update(vat_taxable_base_over_40m=False, entity_type="aktiebolag", vat_has_eu_trade=False, vat_filing_method="electronic")
  made["settings"].update(fiscal_year_start_month=int(made["declaration"]["period"]["start"][5:7]), accounting_method="accrual")
  reconciled = {"is_reconciled": True, "difference": 0, "unmatched_transaction_count": 0, "unmatched_gl_line_count": 0}
  made.update(reconciliation=reconciled, gaps=[], cutoff=None, unattested=0, unbooked=0)
  made.update(periodSource="calendar", sales=[sale for sale in made["sales"] if sale["level"] == "warning"])
  return made


def period_args() -> list[list[Any]]:
  years = [2026, 2000, 2100, 1999, 2101, 2026.5, "2026", " 2026 ", "0x7ea", "", " ", "tjugo", None, True, [2026], {"y": 1}]
  numbers = [1, 4, 5, 12, 13, 0, -1, 2.5, "3", "", None, False, "maj"]
  asked = [{"period_type": kind, "year": year, "period": n} for kind in ("monthly", "quarterly", "yearly") for year in years for n in numbers]
  kinds: list[Any] = ["weekly", None, 3, "", ["monthly"]]
  asked += [{"period_type": kind, "year": 2026, "period": 1} for kind in kinds]
  asked += [
    {},
    {"year": 2026, "period": 3},
    {"period_type": "quarterly", "period": 3},
    {"period_type": "quarterly", "year": 2026},
    {"period_type": "yearly", "year": 2026},
  ]
  return [[args] for args in asked]


def record(export: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
    oracle = ["parity:reports_vat_close_check_oracle.ts", export, str(inputs)]
    subprocess.run(["node", str(HERE / "run.mjs"), *oracle, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  closes = [world() for _ in range(200)] + [calm() for _ in range(100)]
  record("vatCloseCheck", [[made] for made in closes], "vat_close_check")
  record("periodArgs", period_args(), "vat_period_args")
  days = [one_day() for _ in range(200)]
  record("settlementDrift", days, "vat_settlement_drift")
  booked = {row["voucher_label"] for books in (*(made["settlement"] for made in closes), *(day[0] for day in days)) for row in books["rows"]}
  # A verifikat without a series is of series A.
  booked |= {f"{(entry['voucher_series'] or 'A').upper()}-{entry['voucher_number']}" for made in closes for entry in (*made["shaped"], *made["tagged"])}
  record("voucherLabelOrder", [[sorted(booked)]], "voucher_label_order")


if __name__ == "__main__":
  main()
