"""Record the salary.api.02 benefit parity fixtures from Accounted (PLAN §6.2): the rest of src/lib/salary/benefits.ts
(calculateBikeBenefit was recorded by record_salary.py).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_benefits.py       # writes the *.expected.json.gz files

| Fixture (under salary/)                     | TS                                               | Python                                       |
| ------------------------------------------- | ------------------------------------------------ | -------------------------------------------- |
| calculate_car_benefit.expected.json.gz      | src/lib/salary/benefits.ts#calculateCarBenefit   | api.salary.benefits.calculate_car_benefit    |
| get_meal_benefit_value.expected.json.gz     | src/lib/salary/benefits.ts#getMealBenefitValue   | api.salary.benefits.get_meal_benefit_value   |
| calculate_wellness_benefit.expected.json.gz | src/lib/salary/benefits.ts#calculateWellnessBenefit | api.salary.benefits.calculate_wellness_benefit |

The configs are the payroll years' figures that matter to these functions (prisbasbelopp, bilformanSlr, the kostförmån
schablon and the friskvård cap) plus random ones. The inputs are seeded, so a re-record reproduces the files.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
SALARY = HERE.parents[3] / "services/api/src/api/tests/parity/salary"
SEED = 20261122
MODULE = "src/lib/salary/benefits.ts"

CONFIGS = [
  {"prisbasbelopp": 59200, "bilformanSlr": 0.0255, "kostformanHeldag": 310, "kostformanLunch": 124, "kostformanFrukost": 62, "friskvardCap": 5000},
  {"prisbasbelopp": 58800, "bilformanSlr": 0.0262, "kostformanHeldag": 300, "kostformanLunch": 120, "kostformanFrukost": 60, "friskvardCap": 5000},
  {"prisbasbelopp": 57300, "bilformanSlr": 0.0294, "kostformanHeldag": 290, "kostformanLunch": 116, "kostformanFrukost": 58, "friskvardCap": 5000},
]


def config(rng: random.Random) -> dict[str, object]:
  if rng.random() < 0.8:
    return rng.choice(CONFIGS)
  return {
    "prisbasbelopp": rng.randint(40000, 70000),
    "bilformanSlr": rng.randint(0, 500) / 10000,
    "kostformanHeldag": rng.randint(200, 400),
    "kostformanLunch": rng.randint(80, 160),
    "kostformanFrukost": rng.randint(40, 80),
    "friskvardCap": rng.choice([5000, 4000, 6000.5]),
  }


def car_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  fixed = [
    (350000, 3600, False, None, False),
    (500000, 360, True, "electric", False),
    (400000, 3600, True, "electric", False),
    (350000, 3600, False, None, True),
  ]
  for price, tax, env, kind, high in fixed:
    params: dict[str, object] = {"nybilspris": price, "fordonsskatt": tax, "isEnvironmental": env, "highMileage": high}
    if kind:
      params["environmentalType"] = kind
    out.append([params, CONFIGS[0]])
  while len(out) < n:
    params = {
      "nybilspris": rng.choice([rng.randint(100_000, 1_500_000), rng.randint(10_000_000, 150_000_000) / 100, 0, 200000]),
      "fordonsskatt": rng.choice([rng.randint(0, 20000), 360, 3600, rng.randint(0, 2_000_000) / 100]),
      "isEnvironmental": rng.random() < 0.5,
      "highMileage": rng.random() < 0.3,
    }
    if rng.random() < 0.6:
      params["environmentalType"] = rng.choice(["electric", "plugin_hybrid", "gas", "diesel"])
    out.append([params, config(rng)])
  return out


def wellness_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [[3000, 0, CONFIGS[0]], [3000, 3000, CONFIGS[0]], [2500, 2500, CONFIGS[0]], [6000, 0, CONFIGS[0]], [0, 0, CONFIGS[0]]]
  while len(out) < n:
    amount = rng.choice([rng.randint(0, 8000), rng.randint(0, 800_000) / 100, 0.1, 4999.99])
    ytd = rng.choice([0, rng.randint(0, 6000), rng.randint(0, 600_000) / 100])
    out.append([amount, ytd, config(rng)])
  return out


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), MODULE, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("calculateCarBenefit", car_cases(rng, 1_500), SALARY / "calculate_car_benefit.expected.json.gz", t)
    meals = [[kind, c] for c in CONFIGS for kind in ("full_day", "lunch", "breakfast", "dinner")]
    record("getMealBenefitValue", meals, SALARY / "get_meal_benefit_value.expected.json.gz", t)
    record("calculateWellnessBenefit", wellness_cases(rng, 1_000), SALARY / "calculate_wellness_benefit.expected.json.gz", t)


if __name__ == "__main__":
  main()
