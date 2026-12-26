"""Record the closing.api.11 (part 1) fixtures from Accounted (PLAN §6.2): the plan of a K3 component replacement and
the accounts of a nedskrivning.

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api11_components.py  # writes two .expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

type Row = dict[str, object]

ACCOUNTS = {
  "immaterial": ("1012", "1019", "7810"),
  "building": ("1110", "1119", "7821"),
  "equipment": ("1220", "1229", "7832"),
  "machinery": ("1210", "1219", "7831"),
}
PERIODS = [{"id": f"fp-{year}", "period_start": f"{year}-01-01", "period_end": f"{year}-12-31"} for year in range(2023, 2028)]
SHORT_YEARS = [
  {"id": "fp-2023", "period_start": "2023-07-01", "period_end": "2024-12-31"},
  {"id": "fp-2025", "period_start": "2025-01-01", "period_end": "2025-08-31"},
  {"id": "fp-2026", "period_start": "2025-09-01", "period_end": "2026-08-31"},
  {"id": "fp-2027", "period_start": "2026-09-01", "period_end": "2027-08-31"},
]
COSTS = [30_000, 120_000.5, 199_999.99, 260_000, 1_000_000]


def component_row(rng: random.Random, index: int, acquired: str) -> Row:
  opening = rng.choice([0, 0, 1234.56])
  gone = index > 0 and rng.random() < 0.2
  return {
    "id": f"c-{index}",
    "name": f"Del {index}",
    "cost": rng.choice(COSTS),
    "useful_life_months": rng.choice([24, 60, 300, 600, None]),
    "salvage_value": rng.choice([0, 0, 1000.01]),
    "acquisition_date": acquired,
    "depreciation_start_date": rng.choice([None, None, None, "2025-03-01"]),
    "opening_accumulated_depreciation": opening,
    "opening_depreciation_date": "2023-12-31" if opening else None,
    "derecognised_at": "2025-06-30" if gone else None,
    "derecognition_journal_entry_id": "je-gone" if gone else None,
    "sort_order": index,
    "created_at": "2024-01-01T10:00:00+00:00",
  }


def new_component(rng: random.Random) -> Row:
  given: Row = {"name": rng.choice([" Ny del ", "Ny del", "Ny del", "Ny del"]), "cost": rng.choice([*COSTS, 0]), "useful_life_months": rng.choice([60, 360, None])}
  if rng.random() < 0.3:
    given["salvage_value"] = rng.choice([500, 2_000_000])
  if rng.random() < 0.3:
    given["acquisition_date"] = rng.choice(["2026-02-01", "2022-01-01"])
  if rng.random() < 0.2:
    given["depreciation_start_date"] = rng.choice(["2026-09-01", "2020-01-01"])
  return given


def replacement_plan() -> Iterator[list[object]]:
  rng = random.Random("closing.api.11 component replacements")
  for index in range(1500):
    category = rng.choice(list(ACCOUNTS))
    asset_account, accumulated, expense = ACCOUNTS[category]
    acquired = rng.choice(["2023-07-01", "2024-01-01", "2024-05-17", "2025-01-01", "2026-02-01"])
    components = [component_row(rng, n, acquired) for n in range(1 + index % 3)]
    periods = rng.choice([PERIODS, PERIODS, SHORT_YEARS])
    current = next(period for period in periods if period["id"] == "fp-2026")
    adjustments = []
    if rng.random() < 0.08:
      adjustments = [
        {"id": "v-1", "asset_id": "a-1", "component_id": "c-0", "kind": "impairment", "amount": 1500.55, "adjustment_date": "2025-12-31"}
        | {"accumulated_account": "1118", "journal_entry": {"status": rng.choice(["posted", "reversed"])}}
      ]
    asset: Row = {
      "id": "a-1",
      "name": "Fastighet",
      "category": category,
      "acquisition_date": acquired,
      "acquisition_cost": 1_000_000,
      "salvage_value": 0,
      "useful_life_months": 600,
      "bas_asset_account": asset_account,
      "bas_accumulated_account": accumulated,
      "bas_expense_account": expense,
      "disposed_at": None,
      "k3_components": None,
      "components": components,
      "value_adjustments": adjustments,
    }

    schedules: list[Row] = []
    splits: list[Row] = []
    late = rng.random()
    for period in periods:
      if period["period_end"] < acquired or (period["id"] == "fp-2026" and late > 0.08) or (period["id"] == "fp-2027" and late < 0.96):
        continue
      if rng.random() < 0.08:
        continue
      schedules.append({"id": f"s-{period['id']}", "fiscal_period_id": period["id"], "planned_depreciation": 1, "journal_entry_id": rng.choice(["je"] * 12 + [None])})
      splits += [{"schedule_id": f"s-{period['id']}", "component_id": c["id"], "amount": rng.choice([0, 600, 2400.5, 8000])} for c in components]

    given: Row = {
      "replaced_at": rng.choice([current["period_start"], "2026-02-15", "2026-06-30", current["period_end"], current["period_end"], "2024-02-29"][: 6 if rng.random() < 0.3 else 5]),
      "fiscal_period_id": rng.choice(["fp-2026"] * 30 + ["fp-none"]),
    }
    draw = rng.random()
    if draw < 0.7:
      given["new_component"] = new_component(rng)
    elif draw < 0.85:
      given["new_component"] = None
    component_id = rng.choice(["c-0"] * 8 + ["c-1", "c-none"])
    yield [{"asset": asset, "component_id": component_id, "input": given, "periods": periods, "schedules": schedules, "splits": splits}]


def impairment_accounts() -> Iterator[list[object]]:
  categories = ["immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible"]
  for category in categories:
    for account in range(1000, 1300):
      yield [{"category": category, "bas_accumulated_account": str(account), "bas_asset_account": str(account)}]


def main() -> None:
  recordings = {"replacementPlan": replacement_plan, "impairmentAccounts": impairment_accounts}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_component_replacement_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
