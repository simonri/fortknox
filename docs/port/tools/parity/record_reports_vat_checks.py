"""Records runVatDeclarationChecks and withRcBasisGapFindings (reports.api.08) against Node (reports_vat_checks_oracle.ts):

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_vat_checks.py # writes vat_checks and vat_gate.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261227)

RUTOR = [f"ruta{n:02d}" for n in (5, 6, 7, 8, 10, 11, 12, *range(20, 25), 30, 31, 32, *range(35, 43), 48, 49, 50, 60, 61, 62)]
RATES = (0.25, 0.12, 0.06)
SALES = (["ruta05", "ruta06", "ruta07", "ruta08"], ["ruta10", "ruta11", "ruta12"])
REVERSE_CHARGE = (["ruta20", "ruta21", "ruta22", "ruta23", "ruta24"], ["ruta30", "ruta31", "ruta32"])
IMPORT = (["ruta50"], ["ruta60", "ruta61", "ruta62"])
SHAPES = ["none"] * 4 + ["whole"] * 3 + ["near", "partial", "base only", "moms only", "ore", "offset", "stray ore", "apart"]
NAMES = ["Faktureringsavgift", "Utg moms omvänd skattskyldighet", "", "Övriga intäkter"]


def pair(rutor: dict[str, float], base: list[str], moms: list[str]) -> None:
  """One pair of the form: both halves, one of them, too little of one, or öre."""
  shape = rng.choice(SHAPES)
  sign = rng.choice([1, 1, 1, -1])
  for _ in range(0 if shape == "none" else rng.randint(1, 3)):
    rate = rng.randrange(3)
    amount = sign * rng.choice([rng.randint(100, 90_000_000) / 100, float(rng.randint(1, 400_000))])
    if shape in ("ore", "stray ore"):
      amount = sign * rng.choice([3, 3.4, 8, 16, 0.8])
    tax = round(amount * RATES[rate], 2)
    if shape == "near":
      amount += rng.choice([-1, 1]) * rng.choice([0.5, 1, 1.01, amount * 0.005, amount * 0.0051])
    if shape == "partial":
      amount, tax = rng.choice([(amount, tax * rng.random()), (amount * rng.random(), tax)])
    if shape == "stray ore":
      amount *= 1000
    if shape == "apart":
      amount = -amount
    if shape == "offset":
      keys, value = rng.choice([(base, amount), (moms, tax)])
      rutor[keys[0]] = round(rutor[keys[0]] + value, 2)
      rutor[keys[-1]] = round(rutor[keys[-1]] - value, 2)
      continue
    if shape != "moms only":
      key = rng.choice(base)
      rutor[key] = round(rutor[key] + amount, 2)
    if shape != "base only":
      rutor[moms[rate]] = round(rutor[moms[rate]] + tax, 2)


def accounts(numbers: list[str]) -> list[dict[str, Any]]:
  return [
    {"account_number": n, "account_name": rng.choice(NAMES), "amount": rng.randint(-9_000_000, 9_000_000) / 100} for n in rng.sample(numbers, rng.randint(1, 7))
  ]


def context() -> dict[str, Any]:
  made: dict[str, Any] = {}
  if rng.random() < 0.2:
    made["revenueAccountsWithoutRuta"] = accounts([str(n) for n in range(3510, 3600, 10)])
  if rng.random() < 0.2:
    made["vatAccountsWithoutRuta"] = accounts(["2617", "2627", "2637", "2643", "2644", "2619", "2648"])
  if rng.random() < 0.2:
    made["kontantmetodCutoff"] = {
      "incompleteYearEnds": [{"fiscal_period_id": f"fp-{y}", "period_end": f"{y}-12-31"} for y in rng.sample([2024, 2025, 2026], rng.randint(0, 2))],
      "legacyCutoffPeriodEnds": rng.choices(["2025-12-31", "2024-12-31"], k=rng.randint(0, 3)),
      **({"unavailable": True} if rng.random() < 0.3 else {}),
    }
  return made


def case() -> list[Any]:
  rutor = dict.fromkeys(RUTOR, 0.0)
  for base, moms in (SALES, REVERSE_CHARGE, IMPORT):
    pair(rutor, base, moms)
  output = round(sum(rutor[ruta] for ruta in REVERSE_CHARGE[1]), 2)
  mirrored = round(output - rng.choice([0, 0, 0, 0.5, 0.51, output, output / 2]), 2)
  ordinary = rng.choice([0, 0, rng.randint(0, 9_000_000) / 100])
  rutor["ruta48"] = round(mirrored + ordinary, 2)
  net = sum(rutor[ruta] for ruta in (*SALES[1], *REVERSE_CHARGE[1], *IMPORT[1])) - rutor["ruta48"]
  rutor["ruta49"] = round(net + rng.choice([0, 0, 0, 0, 0.5, -0.5, 0.51, 1]), 2)
  totals = {"2641": {"debit": ordinary, "credit": 0}, rng.choice(["2645", "2647"]): {"debit": round(mirrored + 100, 2), "credit": 100}}
  return [rutor, totals if rng.random() < 0.6 else rng.choice([None, {}]), context()]


def gate_case() -> list[Any]:
  """A period of reverse charge: each momssats with its basis whole, a little or much short, credited, or on an account of the
  company's own, at a momssats or at none."""
  rutor = dict.fromkeys(RUTOR, 0.0)
  totals: dict[str, dict[str, float]] = {}
  rates: dict[str, float] = {}
  for rate, ruta, suffix in zip(RATES, REVERSE_CHARGE[1], "567", strict=True):
    if rng.random() < 0.4:
      continue
    basis = rng.choice([1, 1, 1, -1]) * rng.randint(100, 40_000_000) / 100
    rutor[ruta] = round(basis * rate, 2)
    booked = round(basis - rng.choice([0, 0, 0, 0.3, -0.3, 0.5, 0.51, -0.6, basis * 0.003, basis]), 2)
    static = rng.choice([("442", "ruta24"), ("451", "ruta20"), ("453", "ruta21")])
    account, box = (f"{static[0]}{suffix}", static[1])
    if rng.random() < 0.3:
      account, box = rng.choice([("4056", "ruta20"), ("6540", "ruta21"), ("4531", "ruta22")])
      if account in totals:
        continue
      rates[account] = rng.choice([rate, rate, rate, 0.12, 0])
    credited = rng.choice([0, 0, 100, 12.34])
    totals[account] = {"debit": round(booked + credited, 2), "credit": credited}
    rutor[box] = round(rutor[box] + booked, 2)
  rutor["ruta48"] = round(sum(rutor[ruta] for ruta in REVERSE_CHARGE[1]), 2)
  own = {"explicit": sorted(rates), "rates": {a: r for a, r in rates.items() if r}, "boxes": rng.sample(["2617", "2615", "2627", "3041", "2644"], 2)}
  scan = rng.choice([{"status": "pending"}, {"status": "unavailable"}, *({"status": "scanned", "gapCount": n} for n in (0, 1, 1, 2, 3, 13))])
  return [rutor, totals, own, scan, rng.random() < 0.85]


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case} for case in cases]}, ensure_ascii=False))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_vat_checks_oracle.ts", function, str(inputs), "--out", str(OUT / name)], check=True)


def main() -> None:
  record("vatChecks", [case() for _ in range(900)], "vat_checks.expected.json.gz")
  record("vatGate", [gate_case() for _ in range(500)], "vat_gate.expected.json.gz")


if __name__ == "__main__":
  main()
