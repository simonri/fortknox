"""Record the closing.api.04 (part 3) fixtures from Accounted (PLAN §6.2): the year's skattemässiga avskrivning (IL 18 kap.),
its view, preview and saved election over registers and chains of fiscal years, and the bokslut checklist.

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api04_tax.py      # writes tax_*.expected.json.gz and checklist*.expected.json.gz
"""

import gzip
import json
import os
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

type Row = dict[str, object]

METHODS = [("rakenskapsenlig", "huvudregel_30"), ("rakenskapsenlig", "kompletteringsregel_20"), ("restvarde", None)]
YEARS = [("2023-07-01", "2023-12-31"), ("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-12-31"), ("2027-01-01", "2027-12-31")]
CATEGORIES = ["machinery", "equipment", "vehicle", "computer", "computer", "building", "immaterial", "land"]


def ore(rng: random.Random, top: int) -> float:
  return rng.randrange(top * 100) / 100


def compute(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(3000):
    method, rule = rng.choice(METHODS)
    if rng.random() < 0.03:
      rule = None if rule else "huvudregel_30"
    case: Row = {"method": method, "openingTaxValue": rng.choice([0, ore(rng, 500_000), ore(rng, 5000)]), "additions": rng.choice([0, ore(rng, 200_000)])}
    case |= {"disposals": rng.choice([0, 0, ore(rng, 100_000)]), "periodMonths": rng.choice([12, 12, 12, rng.randint(1, 18), 0, 19][: 4 if rng.random() < 0.97 else 6])}
    case["cohorts"] = [
      {"label": str(2025 - i), "acquisitionCost": ore(rng, 100_000), "elapsedMonths": rng.choice([12, 24, 36, 48, 60, rng.randint(1, 80)])}
      for i in range(rng.randint(0, 5))
    ]
    if rule:
      case["selectedRule"] = rule
    if rng.random() < 0.4:
      case["electedDeduction"] = rng.choice([0, ore(rng, 50_000), ore(rng, 500), -1])
    cases.append([case])
  return cases


def months() -> list[list[object]]:
  days = ["2024-01-01", "2024-02-29", "2024-07-01", "2024-12-31", "2025-06-30", "2025-12-31", "2025-13-01", "2025-1-1", ""]
  return [[start, end] for start in days for end in days]


def asset(rng: random.Random, key: str) -> Row:
  acquired = rng.choice(["2022-05-01", "2023-08-01", "2024-01-01", "2024-06-15", "2025-02-01", "2025-12-31", "2026-03-01", "2026-12-31", "2027-02-01"])
  gone = rng.choice([None, None, None, "2025-06-30", "2026-01-01", "2026-08-31", "2027-03-01"])
  proceeds = rng.choice([0, ore(rng, 60_000)]) if gone else None
  return {
    "id": key,
    "name": key,
    "category": rng.choice(CATEGORIES),
    "acquisition_type": rng.choice(["purchase", "purchase", "business_acquisition", "merger", "reclassification"]),
    "acquisition_date": acquired,
    "acquisition_cost": ore(rng, 150_000),
    "disposed_at": gone if gone and gone >= acquired else None,
    "disposed_proceeds": proceeds,
    "disposed_proceeds_vat": round(proceeds * 0.2, 2) if proceeds and rng.random() < 0.5 else 0,
  }


def register(rng: random.Random) -> dict[str, list[Row]]:
  """A chain of fiscal years, some of them missing, unlinked, locked or with a saved election."""
  first = rng.choice([0, 0, 1, 2])
  years = [year for i, year in enumerate(YEARS) if i >= first and (i in (2, 3) or rng.random() < 0.9)]
  method, _ = rng.choice(METHODS)
  saved = rng.choice([0, 0, 1, 2, 3, 5])
  periods: list[Row] = []
  closing: object = None
  for i, (start, end) in enumerate(years):
    period: Row = {"id": f"fp-{end[:4]}", "name": end[:4], "period_start": start, "period_end": end}
    period |= {"previous_period_id": periods[-1]["id"] if periods and rng.random() < 0.7 else None}
    period |= {"is_closed": rng.random() < 0.05, "locked_at": rng.choice([None] * 12 + ["2027-01-01T00:00:00Z"]), "closing_entry_id": None}
    held = i < saved
    opening = closing if closing is not None and rng.random() < 0.9 else ore(rng, 200_000)
    deduction = rng.choice([0, round(float(opening) * 0.2, 2), round(float(opening) * 0.3, 2)])  # type: ignore[arg-type]
    rule = None if method == "restvarde" else rng.choice(["huvudregel_30", "kompletteringsregel_20"])
    values: Row = {"method": method, "rule": rule, "opening_value": opening, "base": opening, "deduction": deduction}
    values |= {"closing_value": round(float(opening) - deduction, 2), "calculation": {"version": 2}}  # type: ignore[arg-type,operator]
    closing = values["closing_value"] if held else None
    periods.append(period | {f"tax_depreciation_{name}": value if held else None for name, value in values.items()})
  return {"fiscal_periods": periods, "assets": [asset(rng, f"a-{n}") for n in range(rng.randint(0, 6))]}


def election(rng: random.Random, tables: dict[str, list[Row]], *, saving: bool) -> Row:
  methods = {row["tax_depreciation_method"] for row in tables["fiscal_periods"]} - {None}
  fitting = [pair for pair in METHODS if pair[0] in methods]
  method, rule = rng.choice(fitting if fitting and rng.random() < 0.85 else METHODS)
  if rng.random() < 0.04:
    rule = None if rule else "huvudregel_30"
  chosen: Row = {"method": method} | ({"selectedRule": rule} if rule else {})
  if rng.random() < 0.45:
    chosen["openingTaxValue"] = ore(rng, 200_000)
  if saving:
    chosen["electedDeduction"] = rng.choice([0, 0, ore(rng, 2000), ore(rng, 60_000), -1 if rng.random() < 0.2 else 10])
    if rng.random() < 0.92:
      chosen["bookConformityConfirmed"] = rng.random() < 0.97
  return chosen


def registers(rng: random.Random, count: int, *, elections: bool = False, saving: bool = False) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(count):
    tables = register(rng)
    period = rng.choice(["fp-2026", "fp-2026", "fp-2025", rng.choice(tables["fiscal_periods"])["id"], "fp-2027"])
    cases.append([tables, period, *([election(rng, tables, saving=saving)] if elections else [])])
  return cases


def checklist(rng: random.Random, keys: list[str]) -> list[list[object]]:
  cases: list[list[object]] = []
  days = [None, "2026-11-30", "2026-12-31", "2027-01-31"]
  for _ in range(400):
    accounts = [
      {
        "kind": rng.choice(["bank", "bank", "skattekonto", "manual", "manual", "manual"]),
        "account_number": rng.choice(["1510", "2440", "2350", "1930", "1630"]),
        "superseded_by": rng.choice([None, None, "bank:1"]),
        "signed_off_through": rng.choice(days),
        "status": rng.choice([None, {"state": "reconciled"}, {"state": "open"}]),
      }
      for _ in range(rng.randint(0, 6))
    ]
    readiness = {"draftCount": rng.randint(0, 1), "unexplainedGaps": rng.randint(0, 1), "trialBalanceBalanced": rng.random() < 0.5}
    rows = [
      {"item_key": key, "state": state, "note": rng.choice([None, "Klart"]), "done_by": None if state == "open" else "u"}
      | {"done_at": None if state == "open" else "2027-01-05T08:00:00+00:00", "updated_by": "u", "updated_at": "2027-01-05T08:00:00+00:00"}
      for key in rng.sample(keys, rng.randint(0, 6))
      for state in [rng.choice(["open", "done", "not_applicable"])]
    ]
    cases.append([rng.choice([None, accounts, accounts]), rng.choice([None, readiness, readiness]), "2026-12-31", rng.choice([None, "k2", "k3"]), rows])
  return cases


def record(name: str, export: str, cases: list[list[object]]) -> Path:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    out = OUT / f"{name}.expected.json.gz"
    command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_tax_depreciation_oracle.ts"), export, str(inputs), "--out", str(out)]
    subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})
  return out


def main() -> None:
  def seeded(name: str, export: str, cases: Callable[[random.Random], list[list[object]]]) -> None:
    record(name, export, cases(random.Random(f"closing.api.04 {name}")))

  seeded("tax_depreciation", "compute", compute)
  record("tax_period_months", "months", months())
  seeded("tax_view", "view", lambda rng: registers(rng, 800))
  seeded("tax_preview", "preview", lambda rng: registers(rng, 800, elections=True))
  seeded("tax_election", "save", lambda rng: registers(rng, 1200, elections=True, saving=True))
  recorded = json.loads(gzip.decompress(record("checklist_catalogue", "catalogue", [[]]).read_bytes()))
  keys = [item["key"] for item in recorded["cases"][0]["result"]]
  seeded("checklist", "checklist", lambda rng: checklist(rng, keys))


if __name__ == "__main__":
  main()
