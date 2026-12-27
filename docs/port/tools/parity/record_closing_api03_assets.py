"""Record the closing.api.03 (part 3) fixtures from Accounted (PLAN §6.2): the asset register's wire shapes, the plan of a component
patch and the split of an opening over the components.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api03_assets.py  # writes four .expected.json.gz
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

IDS = [f"967b285e-2dcb-5661-91f6-68a79984585{n}" for n in range(6)]
ACQUIRED = "2022-01-15"
DATES = ["2022-01-15", "2022-06-30", "2023-01-31", "2021-12-31"]
NAMES = ["Stomme", "Tak", " Hiss ", "Fasad", "Mark"]


def component_row(rng: random.Random, index: int) -> Row:
  opening = rng.choice([0, 0, 1234.56])
  acquired = rng.choice([ACQUIRED, ACQUIRED, "2023-02-01"])
  gone = rng.random() < 0.15
  return {
    "id": IDS[index],
    "name": rng.choice(NAMES).strip(),
    "cost": rng.choice([100_000, 250_000.5, 33_333.33]),
    "useful_life_months": rng.choice([60, 600, 120, None]),
    "salvage_value": rng.choice([0, 0, 1000.01]),
    "acquisition_date": acquired,
    "depreciation_start_date": rng.choice([None, None, acquired, "2023-03-01"]),
    "opening_accumulated_depreciation": opening,
    "opening_depreciation_date": "2023-06-30" if opening else None,
    "derecognised_at": "2024-06-30" if gone else None,
    "derecognition_journal_entry_id": IDS[5] if gone else None,
    "replaces_component_id": rng.choice([None, None, IDS[0]]),
    "sort_order": rng.choice([index, index, 0]),
    "created_at": f"2024-01-0{rng.randint(1, 3)}T10:00:00+00:00",
  }


def asset(rng: random.Random, components: int) -> Row:
  rows = [component_row(rng, index) for index in range(components)]
  disposed = rng.random() < 0.15
  given: Row = {
    "id": IDS[0],
    "user_id": IDS[1],
    "company_id": IDS[2],
    "name": "Kontorshus",
    "category": rng.choice(["building", "computer", "land"]),
    "acquisition_date": ACQUIRED,
    "acquisition_cost": rng.choice([100_000, 250_000.5, 383_333.83]),
    "salvage_value": rng.choice([0, 500.55, None]),
    "useful_life_months": 600,
    "depreciation_method": "linear",
    "bas_asset_account": "1110",
    "bas_accumulated_account": "1119",
    "bas_expense_account": "7821",
    "k3_components": None,
    "components": rows,
    "opening_accumulated_depreciation": rng.choice([0, 0, 1234.565, None]),
    "opening_depreciation_date": rng.choice([None, "2023-12-31"]),
    "notes": rng.choice([None, "Inköpt"]),
    "disposed_at": "2025-06-30" if disposed else None,
    "disposal_type": "sale" if disposed else None,
    "disposed_proceeds": rng.choice([0, 1250.5]) if disposed else None,
    "disposal_journal_entry_id": rng.choice([None, IDS[4]]) if disposed else None,
    "value_adjustments": rng.choice([[], [], [{"id": IDS[3]}]]),
    "created_at": "2024-01-01T10:00:00+00:00",
    "updated_at": "2024-01-02T10:00:00+00:00",
  }
  if rng.random() < 0.5:
    given["acquisition_type"] = rng.choice(["purchase", "merger", "reclassification"])
  if rng.random() < 0.5:
    given["depreciation_start_date"] = rng.choice([None, "2022-03-01"])
  return given


def asset_view() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 asset views")
  for index in range(150):
    given = asset(rng, index % 4)
    if rng.random() < 0.15:
      # A caller that read only the asset row: its projection, and no register.
      del given["components"]
      given["k3_components"] = [{"component_id": IDS[0], "name": "Tak", "cost": 100_000, "useful_life_months": 60, "salvage_value": 0}]
    yield [given, rng.random() < 0.4]


def disposal_view() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 disposals")
  for _ in range(40):
    lines: list[object] = [
      {"account_number": "1930", "debit_amount": 1250.5, "credit_amount": 0, "line_description": "Försäljning"},
      {"account_number": "1220", "debit_amount": 0, "credit_amount": 1250.5},
    ]
    plan: Row = {
      "lines": rng.choice([lines, []]),
      "currentDepreciation": rng.choice([0, 100.1]),
      "accumulatedDepreciation": rng.choice([0, 40_000.35, 100_000]),
      "proceedsGross": rng.choice([0, 1250.5]),
      "proceedsVat": rng.choice([0, 250.1]),
      "vatTreatment": rng.choice([None, "standard_25"]),
      "gainOrLoss": rng.choice([-99.9, 0, 10]),
      "jamkning": {"amount": rng.choice([0, 12.5]), "direction": rng.choice(["none", "decrease"]), "remainingYears": 3},
    }
    if rng.random() < 0.5:
      plan["writtenDown"] = rng.choice([0, 1500.05])
    preview = {"asset": {"name": "Maskin", "acquisition_cost": 100_000.4}, "fiscalPeriod": {"id": IDS[0]}, "plan": plan}
    yield [preview, {"disposal_type": rng.choice(["sale", "scrap"]), "disposed_at": "2025-06-30"}]


def component_input(rng: random.Random, component_id: str | None) -> Row:
  given: Row = {"name": rng.choice(NAMES), "cost": rng.choice([100_000, 250_000.5, 33_333.33]), "useful_life_months": rng.choice([60, 600, 120, None])}
  if component_id:
    given["component_id"] = component_id
  if rng.random() < 0.3:
    given["salvage_value"] = rng.choice([0, 1000.01, 500])
  if rng.random() < 0.3:
    given["acquisition_date"] = rng.choice([None, *DATES])
  if rng.random() < 0.3:
    given["depreciation_start_date"] = rng.choice([None, *DATES])
  if rng.random() < 0.25:
    given["opening_accumulated_depreciation"] = rng.choice([0, 1234.56, 10.075])
  if rng.random() < 0.35:
    given["opening_depreciation_date"] = rng.choice([None, "2023-06-30", "2023-12-31"])
  return given


def component_patch() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 patches")
  for index in range(1200):
    existing = asset(rng, index % 4)
    rows: list[Row] = existing["components"]  # type: ignore[assignment]
    if rows and rng.random() < 0.8:
      existing["acquisition_cost"] = round(sum(row["cost"] for row in rows if row["derecognised_at"] is None), 2)  # type: ignore[misc]
    patch: Row = {}
    draw = rng.random()
    if draw < 0.1:
      patch["k3_components"] = rng.choice([None, []])
    elif draw < 0.75:
      kept = [component_input(rng, str(row["id"])) for row in rows if rng.random() < 0.8]
      # Most of the time the caller sends back what is stored, changed in a field or two.
      for given in kept:
        stored = next(row for row in rows if row["id"] == given["component_id"])
        if rng.random() < 0.6:
          given |= {key: stored[key] for key in ("name", "cost", "useful_life_months")}
      new = [component_input(rng, IDS[4] if rng.random() < 0.05 else None) for _ in range(rng.choice([0, 0, 1, 2]))]
      patch["k3_components"] = kept + new
      if rng.random() < 0.6:
        patch["acquisition_cost"] = round(sum(c["cost"] for c in kept + new), 2) or 1  # type: ignore[misc]
    if rng.random() < 0.2:
      patch["opening_accumulated_depreciation"] = rng.choice([0, 1234.56, 20_000.01])
      patch["opening_depreciation_date"] = rng.choice([None, "2023-12-31", "2024-12-31"])
    if rng.random() < 0.15:
      patch["acquisition_date"] = rng.choice(["2022-01-01", "2022-05-31"])
    if rng.random() < 0.1:
      patch["acquisition_cost"] = rng.choice([100_000, 5])
    if rng.random() < 0.1:
      patch["salvage_value"] = rng.choice([0, 100])
    if rng.random() < 0.3:
      patch |= {"name": "Nytt namn", "notes": None}
    yield [existing, patch]


def allocate_opening() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 openings")
  for _ in range(400):
    components: list[Row] = []
    for _ in range(rng.randint(1, 5)):
      cost = round(rng.uniform(1, 500_000), 2)
      given: Row = {"name": "Del", "cost": cost, "useful_life_months": rng.choice([7, 60, 240, 600, None])}
      if rng.random() < 0.4:
        given["salvage_value"] = rng.choice([0, round(cost / 7, 2), cost])
      if rng.random() < 0.4:
        given["acquisition_date"] = rng.choice([None, *DATES])
      if rng.random() < 0.4:
        given["depreciation_start_date"] = rng.choice([None, *DATES, "2026-01-01"])
      components.append(given)
    base = sum(c["cost"] - c.get("salvage_value", 0) for c in components if c["useful_life_months"] is not None)  # type: ignore[operator, misc]
    amount = rng.choice([0, round(base, 2), round(base * rng.random(), 2), round(base * rng.random(), 3), round(base * 1.1, 2)])
    yield [components, {"amount": amount, "date": rng.choice(["2022-01-15", "2023-12-31", "2024-02-29", "2021-01-01"])}, ACQUIRED]


def main() -> None:
  recordings = {"assetView": asset_view, "disposalView": disposal_view, "componentPatch": component_patch, "allocateOpening": allocate_opening}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_asset_api_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
