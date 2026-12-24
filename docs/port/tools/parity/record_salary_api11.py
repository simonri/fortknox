"""Record the salary.api.11 fixture from Accounted (PLAN §6.2): the arbetsgivaravgiftsunderlag of a year.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api11.py    # writes the *.expected.json.gz file

Fixture (under salary/), TS export -> Python:
- avgifter_basis.expected.json.gz: salary_api11_oracle.ts#avgifterBasis (generateAvgifterBasis) -> build_avgifter_basis

Random rosters over several runs: every stored category and rate (legacy null and växa-stöd rows included), öre in the
underlag, overrides, F-skatt payees and borttag, runs of every status, paid in, after and across the period and the year,
calculated with and without regional support, and with the sats missing from the snapshot.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/salary/avgifter_basis.expected.json.gz"

RATES = {"avgifterTotal": 0.3142, "avgifterReduced65plus": 0.1021, "avgifterYouthRate": 0.2081, "avgifterYouthSalaryCap": 25000}
PARAMS = [RATES, RATES, {**RATES, "salary_regional_support": True}, {"avgifterTotal": 0.3142}, {**RATES, "avgifterTotal": "0.3142"}, {}, None]
CATEGORIES = [
  ("standard", 0.3142),
  ("standard", 0.3142),
  ("reduced_65plus", 0.1021),
  ("youth", 0.2081),
  ("vaxa_stod", 0.1021),
  ("exempt", 0),
  (None, 0.3142),
  (None, 0.1021),
  (None, 0.2081),
]
PAID = ["2026-01-25", "2026-02-25", "2026-02-27", "2026-12-23", "2027-01-08", "2025-12-29"]


def _run(rng: random.Random, n: int) -> dict[str, object]:
  payment_date = rng.choice(PAID)
  year, month = int(payment_date[:4]), int(payment_date[5:7])
  if rng.random() < 0.3:
    year, month = (year - 1, 12) if month == 1 else (year, month - 1)
  status = rng.choice(["booked", "booked", "booked", "booked", "approved", "corrected"])
  params = rng.choice(PARAMS)
  return {"id": f"run-{n}", "period_year": year, "period_month": month, "payment_date": payment_date, "status": status, "calculation_params": params}


def _row(rng: random.Random, n: int, run: dict[str, object]) -> dict[str, object]:
  category, rate = rng.choice(CATEGORIES)
  basis = rng.choice([0, 25000, 25000.5, 30000, 30000.99, round(rng.uniform(100, 90000), 2)])
  return {
    "id": f"row-{n:04d}",
    "avgifter_basis": basis,
    "avgifter_amount": round(basis * rate, 2),
    "avgifter_rate": rate,
    "avgifter_category": category,
    "avgifter_basis_override": rng.choice([None, None, None, None, 0, 12345.67]),
    "avgifter_amount_override": rng.choice([None, None, None, None, 0, 7855, 16075.9]),
    "removed_from_agi": rng.random() < 0.05,
    "employee": {"f_skatt_status": rng.choice(["a_skatt", "a_skatt", "a_skatt", "a_skatt", "f_skatt", "fa_skatt", "not_verified"])},
    "salary_run": run,
  }


def cases() -> list[list[object]]:
  rng = random.Random(1111)
  out: list[list[object]] = [[[], 2026]]
  for _ in range(500):
    runs = [_run(rng, n) for n in range(rng.randint(1, 5))]
    rows = [_row(rng, n, rng.choice(runs)) for n in range(rng.randint(1, 9))]
    out.append([rows, rng.choice([2026, 2026, 2026, 2027, 2025])])
  return out


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
    command = ["node", str(HERE / "run.mjs"), "parity:salary_api11_oracle.ts", "avgifterBasis", str(inputs), "--out", str(OUT)]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
