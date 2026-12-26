"""Record the closing.api.08 (part 2) fixtures from Accounted (PLAN §6.2): the överavskrivningar calculation and the entry it
proposes.

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api08_overavskrivningar.py # writes overavskrivningar*.expected.json.gz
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

FORMS = ["aktiebolag"] * 12 + ["ekonomisk_forening", "enskild_firma", "ideell_forening", "handelsbolag"]
YEARS = [
  [(f"{year}-01-01", f"{year}-12-31") for year in range(2019, 2027)],
  # A förlängt first year, then a brutet räkenskapsår with an omläggning.
  [
    ("2020-03-01", "2021-08-31"),
    ("2021-09-01", "2022-08-31"),
    ("2022-09-01", "2023-08-31"),
    ("2023-09-01", "2024-12-31"),
    ("2025-01-01", "2025-06-30"),
    ("2025-07-01", "2026-06-30"),
  ],
  [("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-12-31")],
]


def ore(rng: random.Random, top: int) -> float:
  return rng.choice([rng.randrange(top), rng.randrange(top * 100) / 100])


def asset(rng: random.Random, start: str, end: str) -> Row:
  years = list(range(int(start[:4]) - 7, int(end[:4]) + 1))
  acquired = f"{rng.choice([*years, *years[-3:]])}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
  category, account = rng.choice(
    [("machinery", "1210"), ("equipment", "1220"), ("vehicle", "1240"), ("computer", "1250"), ("other_tangible", "1290")] * 4
    + [("building", "1110"), ("equipment", "1010"), ("other_tangible", "1291"), ("machinery", "1280"), ("immaterial", "1210")]
  )
  disposed = rng.random() < 0.2
  return {
    "category": category,
    "acquisition_date": acquired,
    "acquisition_cost": ore(rng, 300_000),
    "depreciation_method": rng.choice(["linear"] * 60 + ["declining_30"]),
    "bas_asset_account": account,
    "bas_accumulated_account": account[:3] + "9",
    "disposed_at": rng.choice([start, end, f"{end[:4]}-03-15", f"{int(end[:4]) + 1}-09-30"]) if disposed else None,
    "disposed_proceeds": ore(rng, 90_000) if disposed and rng.random() < 0.8 else None,
    "disposed_proceeds_vat": rng.choice([0, 0, ore(rng, 9_000)]),
    "posted": rng.random() < 0.985,
  }


def side(value: float) -> tuple[float, float]:
  value = round(value, 2)
  return (value, 0) if value >= 0 else (0, -value)


def row(account: str, opening: float, closing: float) -> Row:
  opening_debit, opening_credit = side(opening)
  period_debit, period_credit = side(closing - opening)
  closing_debit, closing_credit = side(closing)
  return {
    "account_number": account,
    "opening_debit": opening_debit,
    "opening_credit": opening_credit,
    "period_debit": period_debit,
    "period_credit": period_credit,
    "closing_debit": closing_debit,
    "closing_credit": closing_credit,
  }


def trial_balance(rng: random.Random, assets: list[Row], start: str, end: str) -> list[Row]:
  """Books that carry the register's acquisition cost (but one case in fifteen), part depreciated, and maybe a reserve."""
  opening: dict[str, float] = {}
  closing: dict[str, float] = {}
  for item in assets:
    cost, account, reduced = float(str(item["acquisition_cost"])), str(item["bas_asset_account"]), str(item["bas_accumulated_account"])
    acquired, disposed = str(item["acquisition_date"]), item["disposed_at"]
    worn = rng.random() * rng.choice([0.4, 0.9])
    if acquired < start and not (disposed and str(disposed) < start):
      opening[account] = opening.get(account, 0) + cost
      opening[reduced] = opening.get(reduced, 0) - round(cost * worn, 2)
    if acquired <= end and not (disposed and str(disposed) <= end):
      closing[account] = closing.get(account, 0) + cost
      closing[reduced] = closing.get(reduced, 0) - round(cost * min(1, worn + 0.2), 2)
  if rng.random() < 0.07:
    closing["1220"] = closing.get("1220", 0) + rng.choice([0.01, 0.02, 1, -500])
  if rng.random() < 0.6:
    held = ore(rng, 60_000)
    opening["2153"] = -held
    closing["2153"] = -rng.choice([held, held, held + ore(rng, 20_000), max(0, held - ore(rng, 20_000))])
  if rng.random() < 0.02:
    closing["1229"] = closing.get("1229", 0) - 2_000_000
  closing["1930"] = ore(rng, 90_000)
  return [row(account, opening.get(account, 0), closing.get(account, 0)) for account in sorted(opening | closing)]


def election(rng: random.Random) -> Row:
  if rng.random() < 0.65:
    return {"status": "needs_method", "isStale": False, "snapshot": None}
  method = rng.choice(["rakenskapsenlig"] * 9 + ["restvarde"])
  rule = None if method == "restvarde" else rng.choice(["huvudregel_30", "kompletteringsregel_20"])
  return {
    "status": rng.choice(["ready"] * 12 + ["needs_rule"]),
    "isStale": rng.random() < 0.07,
    "snapshot": {"method": method, "selectedRule": rule, "closingTaxValue": ore(rng, 300_000)},
  }


def calculations(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(1500):
    spans: list[Row] = [{"id": f"p{index}", "period_start": start, "period_end": end} for index, (start, end) in enumerate(rng.choice(YEARS))]
    current = rng.choice(spans[-2:])
    start, end = str(current["period_start"]), str(current["period_end"])
    assets = [asset(rng, start, end) for _ in range(rng.choice([0, 1, 1, 2, 2, 3, 5]))]
    cases.append(
      [
        {
          "entity_type": rng.choice(FORMS),
          "fiscal_period": current,
          "fiscal_periods": spans,
          "assets": assets,
          "trial_balance": trial_balance(rng, assets, start, end),
          "election": election(rng),
        }
      ]
    )
  return cases


def proposals(rng: random.Random) -> list[list[object]]:
  amounts = [0, 0.004, 0.005, -0.004, -0.005, 0.01, -0.01, 1234.567, 1.005, -1.005]
  amounts += [rng.choice([1, -1]) * rng.randrange(10**8) / 1000 for _ in range(190)]
  categories = [None, "machinery_equipment", "building", "immaterial", "group"]
  return [[amount, rng.choice(categories), rng.choice([None, {"reason": "x", "additionalAmount": 1}])] for amount in amounts]


def record(name: str, export: str, cases: Callable[[random.Random], list[list[object]]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases(random.Random(f"closing.api.08 {name}"))]}))
    command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_overavskrivningar_oracle.ts"), export, str(inputs)]
    command += ["--out", str(OUT / f"{name}.expected.json.gz"), "--conditions", "react-server"]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  record("overavskrivningar", "calculate", calculations)
  record("overavskrivningar_entry", "propose", proposals)


if __name__ == "__main__":
  main()
