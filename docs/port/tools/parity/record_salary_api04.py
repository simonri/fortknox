"""Record the salary.api.04 parity fixtures from Accounted (PLAN §6.2): the vacation day value.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api04.py          # writes the *.expected.json.gz files

| Fixture (under salary/)                  | TS                                                   | Python                                        |
| ---------------------------------------- | ---------------------------------------------------- | --------------------------------------------- |
| day_value_sek.expected.json.gz           | src/lib/salary/semesterberedning.ts#dayValueSek      | api.salary.semesterberedning.day_value_sek    |

The day value grid covers both vacation rules, monthly and
hourly pay, part-time degrees, a kollektivavtal semesterlön rate above and below the statutory one, and the
semestertillägg rate set, null and absent, short weeks, and the vacation_day_value convention absent and either value.
The inputs are seeded, so a re-record reproduces the file. calculate_lone_vaxling.expected.json.gz keeps its recording at
b0b481b9d: calculateLoneVaxling is gone at f55bc8614.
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


def day_value_cases(rng: random.Random, n: int) -> list[list[object]]:
  base = {
    "vacation_rule": "procentregeln",
    "vacation_days_per_year": 25,
    "vacation_pay_rate": None,
    "salary_type": "monthly",
    "monthly_salary": 30000,
    "employment_degree": 50,
    "hourly_rate": None,
    "hours_per_week": 20,
    "workdays_per_week": 5,
  }
  out: list[list[object]] = [
    [base],
    [{**base, "employment_degree": 100}],
    [{**base, "vacation_rule": "sammaloneregeln"}],
    [{**base, "vacation_rule": "sammaloneregeln", "semestertillagg_rate": 0.008}],
    [{**base, "salary_type": "hourly", "hourly_rate": 200, "hours_per_week": None}],
    [{**base, "vacation_pay_rate": 0.135}],
  ]
  while len(out) < n:
    emp: dict[str, object] = {
      "vacation_rule": rng.choice(["procentregeln", "sammaloneregeln", "none", "semesterersattning"]),
      "vacation_days_per_year": rng.choice([25, 25, 30, 28, 0, rng.randint(20, 35)]),
      "vacation_pay_rate": rng.choice([None, None, 0.12, 0.13, 0.145, 0.1, rng.randint(0, 2000) / 10000]),
      "salary_type": rng.choice(["monthly", "monthly", "hourly"]),
      "monthly_salary": rng.choice([None, 0, rng.randint(15000, 90000), rng.randint(1_500_000, 9_000_000) / 100]),
      "employment_degree": rng.choice([None, 100, 100, 50, 75, 10, 62.5, rng.randint(1, 100)]),
      "hourly_rate": rng.choice([None, 0, rng.randint(150, 500), rng.randint(15000, 50000) / 100]),
      "hours_per_week": rng.choice([None, 40, 20, 4, rng.randint(1, 40), 37.5]),
      "workdays_per_week": rng.choice([None, 5, 5, 1, 2, 3, 3.5, 4, 4.2, 7]),
    }
    roll = rng.random()
    if roll < 0.3:
      emp["semestertillagg_rate"] = rng.choice([0.0043, 0.008, 0.0062, rng.randint(0, 200) / 10000])
    elif roll < 0.5:
      emp["semestertillagg_rate"] = None
    policy = rng.choice([None, "daily_divisor", "percent_4_6"])
    out.append([emp] if policy is None else [emp, policy])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/salary/semesterberedning.ts", "dayValueSek", day_value_cases(rng, 1_500), SALARY / "day_value_sek.expected.json.gz", t)


if __name__ == "__main__":
  main()
