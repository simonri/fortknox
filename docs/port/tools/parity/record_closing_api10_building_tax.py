"""Record the closing.api.10 (part 3) fixtures from Accounted (PLAN §6.2): the tax plan of a building (IL 19 and 20 kap.),
INK2S 4.9 and the register's carrying amount at a day.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api10_building_tax.py # writes building_tax_*.expected.json.gz and carrying_amount.expected.json.gz
"""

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

PERIODS = [
  {"period_start": start, "period_end": end}
  for start, end in [
    ("2024-01-01", "2024-12-31"),
    ("2025-01-01", "2025-12-31"),
    ("2026-01-01", "2026-12-31"),
    ("2026-01-01", "2026-06-30"),
    ("2025-07-01", "2026-12-31"),
    ("2026-02-17", "2026-12-31"),
  ]
]
ACQUIRED = ["1977-01-01", "2004-02-29", "2019-07-15", "2020-01-31", "2021-01-01", "2022-05-01", "2025-11-30", "2026-01-01", "2026-08-10", "2027-01-01"]
GONE = [None, None, None, "2025-12-31", "2026-01-01", "2026-06-30", "2026-12-31"]


def ore(rng: random.Random, top: int) -> float:
  return rng.randrange(top * 100) / 100


def component(rng: random.Random, key: str, sort: int) -> Row:
  opening = rng.choice([0, ore(rng, 50_000)])
  return {
    "id": key,
    "name": key,
    "cost": str(ore(rng, 2_000_000)),
    "useful_life_months": rng.choice([600, 300, None]),
    "salvage_value": "0",
    "acquisition_date": rng.choice(["2020-01-01", "2026-07-01"]),
    "depreciation_start_date": None,
    "opening_accumulated_depreciation": str(opening),
    "opening_depreciation_date": "2024-12-31" if opening else None,
    "derecognised_at": rng.choice([None, None, "2025-06-30", "2026-12-31"]),
    "sort_order": sort,
    "created_at": "2020-01-01T00:00:00Z",
  }


def write_down(rng: random.Random, asset: str, components: list[Row]) -> Row:
  row: Row = {"id": f"v-{rng.random()}", "asset_id": asset, "component_id": rng.choice(components)["id"] if components else None}
  row |= {
    "kind": rng.choice(["impairment", "impairment", "impairment_reversal"]),
    "adjustment_date": rng.choice(["2025-12-31", "2026-06-30", "2026-12-31", "2027-12-31"]),
  }
  return row | {"amount": ore(rng, 40_000), "accumulated_account": "1118", "journal_entry": {"status": rng.choice(["posted", "posted", "reversed"])}}


def asset(rng: random.Random, key: str = "b-1") -> Row:
  components = [component(rng, f"{key}-{n}", n) for n in range(rng.choice([0, 0, 1, 3]))]
  acquired = rng.choice(ACQUIRED)
  gone = rng.choice(GONE)
  return {
    "id": key,
    "name": f"Hus {key}",
    "category": rng.choice(["building", "building", "building", "land_improvement", "land", "machinery"]),
    "acquisition_date": acquired,
    "acquisition_cost": ore(rng, 5_000_000),
    "opening_accumulated_depreciation": rng.choice([0, ore(rng, 100_000)]),
    "disposed_at": gone if gone and gone >= acquired else None,
    "k3_components": None,
    "components": components,
    "value_adjustments": [write_down(rng, key, components) for _ in range(rng.randint(0, 3))],
    "tax_depreciation_rate": rng.choice([None, 2, 2, 4, 5, 10, 2.125, 3.333, 33.3]),
    "tax_depreciation_from": rng.choice([None, None, "2018-01-01", "2023-03-31", "2026-03-15"]),
    "tax_primary_allowance": rng.random() < 0.4,
    "tax_plan_applies_from": rng.choice([None, None, "2020-01-01", "2026-01-01"]),
  }


def plans(rng: random.Random) -> list[list[object]]:
  return [[asset(rng), rng.choice(PERIODS)] for _ in range(4000)]


def adjustments(rng: random.Random) -> list[list[object]]:
  return [
    [
      [{"asset": asset(rng, f"b-{n}"), "book": rng.choice([0, 0.004, ore(rng, 90_000), -ore(rng, 9000)])} for n in range(rng.randint(0, 5))],
      rng.choice(PERIODS),
    ]
    for _ in range(1000)
  ]


def carrying(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(2000):
    held = asset(rng)
    charged = {row["id"]: ore(rng, 20_000) for row in held["components"] if rng.random() < 0.8}  # type: ignore[attr-defined]
    cases.append([held, rng.choice(["2025-12-31", "2026-06-30", "2026-12-31"]), ore(rng, 200_000), charged])
  return cases


def main() -> None:
  recordings: list[tuple[str, str, Callable[[random.Random], list[list[object]]]]] = [
    ("building_tax_plan", "taxPlan", plans),
    ("building_tax_adjustment", "adjustment", adjustments),
    ("carrying_amount", "carryingAmount", carrying),
  ]
  for name, export, cases in recordings:
    with tempfile.TemporaryDirectory() as tmp:
      inputs = Path(tmp) / f"{name}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases(random.Random(f"closing.api.10 {name}"))]}))
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_building_tax_oracle.ts"), export, str(inputs)]
      subprocess.run([*command, "--out", str(OUT / f"{name}.expected.json.gz")], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
