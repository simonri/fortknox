"""Record the closing.api.01 (part 1) fixtures from Accounted (PLAN §6.2): the year-end accrual proposals and the
roll-forward note on anläggningstillgångar.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api01.py   # writes the *.expected.json.gz files

Fixtures (under closing/), TS export -> Python:
- date_range.expected.json.gz: date-range-parser.ts#parseInvoiceDateRange -> parse_invoice_date_range
- audit_fee, manual_prepaid, manual_accrued, revenue_deferral, accrued_interest, accrued_utility: the calculators of
  accrual-detector.ts -> propose_*
- vacation.expected.json.gz: assessVacationLiability -> assess_vacation_liability, the two reports given
- periodisering.expected.json.gz: detectPeriodisering -> suggest_periodiseringar, the invoice rows given
- templates.expected.json.gz: templates.ts PERIODISERING_TEMPLATES
- rollforward, rollforward_totals, asset_note: anlaggningstillgangar-note.ts buildRollforward,
  computeRollforwardTotals and buildAnlaggningstillgangarNote -> their snake_case ports
- depreciation_principles.expected.json.gz: depreciationPrinciples -> depreciation_principles
- note_kronor.expected.json.gz: pdf-format.ts#formatNoteKronor -> format_note_kronor

Every separator and month name of the parser with dates around month ends and leap days; amounts on and around half
kronor and the materiality limits; staffs on both cost accounts with and without a delta; assets acquired, disposed and
written down before, during and after the year, by every acquisition type.
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"
CLOSING_DATES = ["2024-02-28", "2025-06-30", "2025-12-31", "2026-12-31"]
MONTHS = ["jan", "januari", "feb", "februari", "mar", "mars", "apr", "april", "maj", "jun", "juni", "jul", "juli", "aug", "augusti", "sep", "september"]
MONTHS += ["okt", "oktober", "nov", "november", "dec", "december", "march", "Dec", "JUNI"]
SEPARATORS = [" - ", "-", " \u2013 ", "\u2014", " till ", " TILL ", " t.o.m. ", " tom ", " t o m ", " to ", " ", "\u00a0-\u00a0", "  till  "]

type Cases = list[list[object]]


def _amount(rng: random.Random, high: float) -> float:
  return round(rng.uniform(0, high), 2)


def _day(rng: random.Random, first: str, last: str) -> str:
  start = date.fromisoformat(first)
  return (start + timedelta(rng.randint(0, (date.fromisoformat(last) - start).days))).isoformat()


def _written_date(rng: random.Random, kind: str) -> str:
  year = rng.choice([1900, 2000, 2023, 2024, 2025, 2026, 2027, 2028])
  month, day = rng.randint(1, 12), rng.choice([1, 15, 28, 29, 30, 31])
  if rng.random() < 0.05:
    month, day = rng.choice([(0, 1), (13, 1), (2, 30), (4, 31), (5, 0)])
  if kind == "iso":
    return f"{year}-{month:02d}-{day:02d}"
  if kind == "month":
    return f"{year}-{month:02d}"
  name = rng.choice(MONTHS)
  return f"{name} {year}" if rng.random() < 0.4 else f"{day} {name} {year}"


def _window_text(rng: random.Random) -> str:
  kind = rng.choice(["iso", "month", "swedish"])
  other = kind if rng.random() < 0.95 else "iso"
  before, after = rng.choice(["", "period: ", "Avtal ", "nr 12-", "x", "Giltig från "]), rng.choice(["", ".", " (12 mån)", "-01", "5"])
  return f"{before}{_written_date(rng, kind)}{rng.choice(SEPARATORS)}{_written_date(rng, other)}{after}"


def date_range() -> Cases:
  rng = random.Random(1)
  fixed: list[object] = [None, "", "Faktura daterad 2026-01-01", "2026-01-01 till 2026-01-01", "0050-02-01 till 2026-01-31", "0004-02 till 2026-01"]
  fixed += ["2026-13-01 till 2026-12-31 1 jan 2026 - 31 dec 2026", "2026-02-01 till 2026-01-01, 2026-01 till 2026-03", "feb 0004 till feb 2026"]
  return [[text] for text in [*fixed, *(_window_text(rng) for _ in range(3000))]]


def _amounts(rng: random.Random) -> list[float]:
  return [0, -5, 0.49, 0.5, 1.5, 2.5, 999.5, 18000, 12345.67, *(_amount(rng, 500000) for _ in range(20))]


def audit_fee() -> Cases:
  rng = random.Random(2)
  accounts: list[dict[str, object]] = [{}, {"liabilityAccount": "2991"}, {"liabilityAccount": "2992"}]
  return [[{"amount": amount, "closingDate": day, **account}] for amount in _amounts(rng) for day in CLOSING_DATES for account in accounts]


def _manual(seed: int, **accounts: list[str]) -> Cases:
  rng = random.Random(seed)
  return [
    [{"amount": amount, "closingDate": day, "description": rng.choice(["Hyra dec", "Försäkring 2026", ""]), **{k: rng.choice(v) for k, v in accounts.items()}}]
    for amount in _amounts(rng)
    for day in CLOSING_DATES
  ]


def manual_prepaid() -> Cases:
  return _manual(3, expenseAccount=["6310", "5010"], prepaidAccount=["1710", "1730", "1790", "1810", "171", "17100"])


def manual_accrued() -> Cases:
  return _manual(4, expenseAccount=["5010", "8410"], accruedAccount=["2960", "2990", "1990", "29900"])


def revenue_deferral() -> Cases:
  return _manual(5, revenueAccount=["3000", "3001"], deferredAccount=["2970", "2990", "1710"])


def accrued_interest() -> Cases:
  return _manual(6, expenseAccount=["8410"], accruedAccount=["2960", "2940", "1960"])


def accrued_utility() -> Cases:
  return _manual(7, expenseAccount=["5020"], accruedAccount=["2990", "1990"])


def vacation() -> Cases:
  rng = random.Random(8)
  out: Cases = []
  for _ in range(600):
    closing = rng.choice(CLOSING_DATES)
    rows = []
    for n in range(rng.choice([0, 1, 2, 3, 8])):
      days, value = round(rng.uniform(0, 30), 2), _amount(rng, 4000)
      rows.append(
        {
          "employeeId": f"e{n}",
          "employeeName": f"Anställd {n}",
          "employmentStart": _day(rng, "2020-01-01", "2027-03-01"),
          "vacationRule": rng.choice(["procentregeln", "sammaloneregeln"]),
          "vacationDaysEntitled": 25,
          "liabilityDays": days,
          "dayValue": value,
          "dayValueEstimated": rng.random() < 0.3,
          "earningPay": rng.choice([0, _amount(rng, 9000)]),
          "variablePay": rng.choice([0, 400]),
          "computedLiability": 0 if rng.random() < 0.1 else round(days * value, 2),
          "liabilityChangeAccount": rng.choice(["7090", "7290"]),
        }
      )
    computed = round(sum(float(str(row["computedLiability"])) for row in rows), 2)
    booked = rng.choice([0, 0.5, round(computed), computed + 0.6, max(0, computed - 1.5), _amount(rng, 300000), 1361046])
    balance = {"account_number": "2920", "closing_credit": round(booked, 2), "closing_debit": rng.choice([0, 0, 0, 2500.25])}
    trial_balance = {"rows": [{"account_number": "1930", "closing_credit": 0, "closing_debit": 10}, *([balance] if rng.random() < 0.95 else [])]}
    report = {"rows": rows, "totals": {"computedLiability": computed}, "vacationYearStart": f"{closing[:4]}-01-01"}
    out.append([report, trial_balance, closing, rng.random() < 0.5])
  return out


def periodisering() -> Cases:
  rng = random.Random(9)
  out: Cases = []

  def invoice(n: int, supplier: bool, year: int) -> dict[str, object]:
    first = _day(rng, f"{year}-01-01", f"{year + 1}-06-30")
    text = f"period {first} till {_day(rng, first, f'{year + 2}-12-31')}"
    in_notes, currency = rng.random() < 0.6, rng.choice([None, "SEK", "SEK", "EUR"])
    items = [{"description": "Rad utan period"}, {"description": "Rad" if in_notes else text}]
    accounts = rng.choice([["5800", "6540"], ["7610", "6540"], ["7830", "7990"]])
    return {
      "id": f"{'s' if supplier else 'c'}{n}",
      ("supplier_invoice_number" if supplier else "invoice_number"): rng.choice([None, f"F-{n}"]),
      "subtotal": rng.choice([0, 4999.99, 5000, 6999.99, 7000, _amount(rng, 12000), _amount(rng, 90000)]),
      "currency": currency,
      "subtotal_sek": rng.choice([None, 0, _amount(rng, 14000)]),
      "notes": text if in_notes else rng.choice([None, "Tack för köpet"]),
      ("suppliers" if supplier else "customers"): rng.choice([None, {"name": f"Part {n}"}]),
      ("supplier_invoice_items" if supplier else "invoice_items"): [
        {**item, "account_number": account} if supplier else item for item, account in zip(items, accounts, strict=True)
      ],
    }

  for _ in range(400):
    year = rng.choice([2024, 2025, 2026])
    customers = [invoice(n, False, year) for n in range(rng.randint(0, 3))]
    suppliers = [invoice(n, True, year) for n in range(rng.randint(0, 4))]
    period = {"period_start": f"{year}-01-01", "period_end": f"{year}-12-31"}
    entity = rng.choice([None, "aktiebolag", "enskild_firma", "ideell_forening", "ekonomisk_forening"])
    out.append([customers, suppliers, period, rng.choice(["k2", "k3", None]), entity])
  return out


def _assets(rng: random.Random) -> list[dict[str, object]]:
  categories = ["immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible", "okänd"]
  out = []
  for _ in range(rng.randint(0, 8)):
    acquired = _day(rng, "2020-01-01", "2026-06-30")
    row: dict[str, object] = {
      "category": rng.choice(categories),
      "acquisition_date": acquired,
      "acquisition_cost": rng.choice([60000, _amount(rng, 900000)]),
      "salvage_value": 0,
      "useful_life_months": rng.choice([0, 36, 60, 90, 120, 600]),
      "disposed_at": _day(rng, acquired, "2026-12-31") if rng.random() < 0.3 else None,
      "figures": {key: rng.choice([0, 0.5, _amount(rng, 90000)]) for key in ("ibAck", "aretsAvskrivning", "avgaendeAck")},
    }
    if rng.random() < 0.6:
      row["acquisition_type"] = rng.choice(["purchase", "business_acquisition", "merger", "reclassification"])
    if rng.random() < 0.4:
      row["writeDowns"] = {key: rng.choice([0, 0, _amount(rng, 20000)]) for key in ("opening", "writtenDown", "reversed", "disposed", "closing")}
    out.append(row)
  return out


def rollforward() -> Cases:
  rng = random.Random(10)
  return [[_assets(rng), "2025-01-01", "2025-12-31"] for _ in range(400)]


def rollforward_totals() -> Cases:
  rng = random.Random(11)
  return [[_assets(rng), "2025-01-01", "2025-12-31"] for _ in range(200)]


def asset_note() -> Cases:
  rng = random.Random(12)
  return [[{"noteNumber": n % 9, "assets": _assets(rng), "periodStart": "2025-01-01", "periodEnd": "2025-12-31"}] for n in range(300)]


def depreciation_principles() -> Cases:
  rng = random.Random(13)
  return [[_assets(rng)] for _ in range(200)]


def note_kronor() -> Cases:
  rng = random.Random(14)
  return [[amount] for amount in [0, -0.4, -0.5, -0.6, 0.5, 999.5, 1000, -1000, *(round(rng.uniform(-2e7, 2e7), 2) for _ in range(500))]]


DETECTOR = "src/lib/bokslut/accruals/accrual-detector.ts"
ORACLE = "parity:closing_accruals_oracle.ts"
NOTE = "src/lib/bokslut/arsredovisning/anlaggningstillgangar-note.ts"
FIXTURES: list[tuple[str, str, Callable[[], Cases]]] = [
  ("src/lib/bokslut/accruals/date-range-parser.ts", "parseInvoiceDateRange", date_range),
  (DETECTOR, "proposeAuditFee", audit_fee),
  (DETECTOR, "proposeManualPrepaid", manual_prepaid),
  (DETECTOR, "proposeManualAccrued", manual_accrued),
  (DETECTOR, "proposeRevenueDeferral", revenue_deferral),
  (DETECTOR, "proposeAccruedInterest", accrued_interest),
  (DETECTOR, "proposeAccruedUtility", accrued_utility),
  (ORACLE, "vacation", vacation),
  (ORACLE, "periodisering", periodisering),
  (ORACLE, "templates", lambda: [[]]),
  (NOTE, "buildRollforward", rollforward),
  (NOTE, "computeRollforwardTotals", rollforward_totals),
  (NOTE, "buildAnlaggningstillgangarNote", asset_note),
  (NOTE, "depreciationPrinciples", depreciation_principles),
  ("src/lib/bokslut/arsredovisning/pdf-format.ts", "formatNoteKronor", note_kronor),
]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    for module, export, cases in FIXTURES:
      name = export if cases.__name__ == "<lambda>" else cases.__name__
      inputs = Path(tmp) / f"{name}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
      subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
