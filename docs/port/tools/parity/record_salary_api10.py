"""Record the salary.api.10 parity fixtures from Accounted (PLAN §6.2): traktamente and milersättning, and the v1
worked-days request contract.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api10.py          # writes the *.expected.json.gz files

| Fixture (under salary/)                  | TS                                                        | Python                                          |
| ---------------------------------------- | --------------------------------------------------------- | ----------------------------------------------- |
| traktamente.expected.json.gz             | src/lib/salary/traktamente.ts#calculateTraktamente        | api.salary.traktamente.calculate_traktamente    |
| mileage_allowance.expected.json.gz       | src/lib/salary/traktamente.ts#calculateMileageAllowance   | api.salary.traktamente.calculate_mileage_allowance |
| api_worked_days_schemas.expected.json.gz | parity:salary_api10_oracle.ts#apiWorkedDaysIssues         | api.salary.worked_days.ApiWorkedDays*Schema     |

The traktamente grid is every trip type and meal option, the tremånadersregeln boundaries (2/3/23/24 months and a
fractional month), whole, half and odd day counts, and configs with the 2026 schabloner and odd-öre rates. The mileage
grid is every vehicle type, paid rates below, at and above the tax-free rate, and fractional mil. The schema bodies
cover each field's checks, the from/to and start/end refinements and the 1..92 days bounds. Seeded, so a re-record
reproduces the files.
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
SEED = 20261124

TRIP_TYPES = ["full_day", "half_day", "night"]
MEALS = ["none", "breakfast", "lunch", "dinner", "lunch_dinner", "all"]
VEHICLES = ["own_car", "company_car_fossil", "company_car_electric"]

BASE_CONFIG = {
  "traktamenteHeldag": 300,
  "traktamenteHalvdag": 150,
  "traktamenteNatt": 150,
  "milersattningEgenBil": 25,
  "milersattningFormansbilFossil": 12,
  "milersattningFormansbilEl": 9.5,
}


def _config(rng: random.Random) -> dict[str, object]:
  if rng.random() < 0.5:
    return dict(BASE_CONFIG)
  return {
    "traktamenteHeldag": rng.choice([290, 300, 310, 299.99, round(rng.uniform(100, 400), 2)]),
    "traktamenteHalvdag": rng.choice([145, 150, 155, 149.95, round(rng.uniform(50, 200), 2)]),
    "traktamenteNatt": rng.choice([145, 150, 155, 77.77, round(rng.uniform(50, 200), 2)]),
    "milersattningEgenBil": rng.choice([18.5, 25, 25.01, round(rng.uniform(5, 40), 2)]),
    "milersattningFormansbilFossil": rng.choice([6.5, 12, 12.03, round(rng.uniform(2, 20), 2)]),
    "milersattningFormansbilEl": rng.choice([2.5, 9.5, 9.55, round(rng.uniform(1, 15), 2)]),
  }


def traktamente_cases(rng: random.Random) -> list[list[object]]:
  out: list[list[object]] = []
  for trip in TRIP_TYPES:
    for meals in MEALS:
      for months in (0, 2, 3, 4, 23, 24, 25, 2.5):
        out.append([{"tripType": trip, "days": 3, "mealsProvided": meals, "consecutiveMonths": months, "config": dict(BASE_CONFIG)}])
  while len(out) < 1_200:
    out.append(
      [
        {
          "tripType": rng.choice(TRIP_TYPES),
          "days": rng.choice([0, 1, 2, 5, 0.5, 1.5, rng.randint(1, 60), round(rng.uniform(0, 30), 1)]),
          "mealsProvided": rng.choice(MEALS),
          "consecutiveMonths": rng.choice([0, 1, 2, 3, 12, 23, 24, 36, rng.randint(0, 60), round(rng.uniform(0, 30), 1)]),
          "config": _config(rng),
        }
      ]
    )
  return out


def mileage_cases(rng: random.Random) -> list[list[object]]:
  out: list[list[object]] = []
  for vehicle in VEHICLES:
    for paid in (0, 9.5, 12, 18.5, 25, 30):
      for mil in (0, 1, 10, 12.3):
        out.append([{"mil": mil, "vehicleType": vehicle, "paidPerMil": paid, "config": dict(BASE_CONFIG)}])
  while len(out) < 1_000:
    out.append(
      [
        {
          "mil": rng.choice([0.1, 1, 2.5, rng.randint(1, 500), round(rng.uniform(0, 200), 1), round(rng.uniform(0, 200), 2)]),
          "vehicleType": rng.choice(VEHICLES),
          "paidPerMil": rng.choice([0, 9.5, 12, 25, 30, round(rng.uniform(0, 50), 2)]),
          "config": _config(rng),
        }
      ]
    )
  return out


def _day(**over: object) -> dict[str, object]:
  return {"work_date": "2026-03-02", "hours": 8, **over}


def schema_cases() -> list[list[object]]:
  bodies: list[tuple[str, object]] = [
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01", "to": "2026-03-31"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01", "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-31", "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-3-1", "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01\n", "to": "x"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {}),
    ("ApiWorkedDaysRangeSchema", {"from": 20260301, "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01", "to": "2026-03-31", "extra": 1}),
    ("ApiWorkedDaySchema", _day()),
    ("ApiWorkedDaySchema", _day(hours=24)),
    ("ApiWorkedDaySchema", _day(hours=24.01)),
    ("ApiWorkedDaySchema", _day(hours=0)),
    ("ApiWorkedDaySchema", _day(hours=-1)),
    ("ApiWorkedDaySchema", _day(hours=0.25)),
    ("ApiWorkedDaySchema", _day(hours="8")),
    ("ApiWorkedDaySchema", {"work_date": "2026-03-02"}),
    ("ApiWorkedDaySchema", _day(start_time="22:00", end_time="06:00")),
    ("ApiWorkedDaySchema", _day(start_time="22:00:00", end_time="06:00:30")),
    ("ApiWorkedDaySchema", _day(start_time="22:00")),
    ("ApiWorkedDaySchema", _day(end_time="06:00")),
    ("ApiWorkedDaySchema", _day(start_time="22:00", end_time=None)),
    ("ApiWorkedDaySchema", _day(start_time="2200", end_time="06:00")),
    ("ApiWorkedDaySchema", _day(start_time="22:00\n", end_time="06:00")),
    ("ApiWorkedDaySchema", _day(notes="Halvdag")),
    ("ApiWorkedDaySchema", _day(notes="x" * 2000)),
    ("ApiWorkedDaySchema", _day(notes="x" * 2001)),
    ("ApiWorkedDaySchema", _day(notes="😀" * 1001)),
    ("ApiWorkedDaySchema", _day(notes=None)),
    ("ApiWorkedDaySchema", _day(salary_run_employee_id="550e8400-e29b-41d4-a716-446655440000")),
    ("ApiWorkedDaySchema", _day(work_date="02-03-2026", hours=30, start_time="x")),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day()]}),
    ("ApiWorkedDaysUpsertSchema", {"days": []}),
    ("ApiWorkedDaysUpsertSchema", {}),
    ("ApiWorkedDaysUpsertSchema", {"days": "x"}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day(), _day(work_date="2026-03-03", hours=0, start_time="08:00")]}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day(work_date=f"2026-01-{i + 1:02d}" if i < 31 else "2026-02-01") for i in range(92)]}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day() for _ in range(93)]}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day(hours=-1) for _ in range(93)]}),
  ]
  return [[name, json.dumps(body, ensure_ascii=False)] for name, body in bodies]


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/salary/traktamente.ts", "calculateTraktamente", traktamente_cases(rng), SALARY / "traktamente.expected.json.gz", t)
    record("src/lib/salary/traktamente.ts", "calculateMileageAllowance", mileage_cases(rng), SALARY / "mileage_allowance.expected.json.gz", t)
    record("parity:salary_api10_oracle.ts", "apiWorkedDaysIssues", schema_cases(), SALARY / "api_worked_days_schemas.expected.json.gz", t)


if __name__ == "__main__":
  main()
