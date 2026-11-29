"""Re-record the purchasing.api.01 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api01.py         # writes the *.expected.json.gz files

- `summarize_trips`: lib/mileage/mileage-service.ts summarizeTrips, the milersättning amounts of the körjournal
  verifikat, over 1,500 seeded trip sets (every vehicle type, one-decimal distances that sum across öre ties, rates
  with öre and half-krona parts, the 2026 schablon).
- `mileage_trips_to_csv`: lib/mileage/csv-export.ts mileageTripsToCsv over 300 seeded körjournal pages (formula
  triggers, quotes, semicolons and newlines in user text, decimal and integral distances, booked and draft rows,
  voucher and driver labels present and missing).

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
SEED = 20261119
VEHICLES = ("own_car", "company_car_fossil", "company_car_electric")


def _config(rng: random.Random) -> dict[str, float]:
  if rng.random() < 0.3:
    return {"milersattningEgenBil": 25, "milersattningFormansbilFossil": 12, "milersattningFormansbilEl": 9.5}
  return {
    "milersattningEgenBil": rng.choice([18.5, 25, 25.25, 30.05, 12.345]),
    "milersattningFormansbilFossil": rng.choice([12, 6.5, 11.75, 12.05]),
    "milersattningFormansbilEl": rng.choice([9.5, 4.25, 9.95, 2.5]),
  }


def _distance(rng: random.Random) -> float | int:
  roll = rng.random()
  if roll < 0.2:
    return rng.randint(1, 400)
  if roll < 0.3:
    return rng.choice([0.1, 0.5, 0.05, 0.15, 0.25, 1.05, 2.45, 10.05])
  return round(rng.uniform(0.1, 650), 1)


def summarize_cases(rng: random.Random) -> list[dict[str, object]]:
  cases = []
  for _ in range(1500):
    trips = [{"vehicle_type": rng.choice(VEHICLES), "distance_km": _distance(rng)} for _ in range(rng.randint(1, 40))]
    cases.append({"args": [trips, _config(rng)]})
  return cases


_TEXTS = ["Kontoret", "Kunden AB", "=SUM(A1)", "+46 70", "-minus", "@user", "\tflik", 'Citat "x"', "semi;kolon", "rad\nbrytning", "Malmö", "", "Ärende 1"]


def csv_cases(rng: random.Random) -> list[dict[str, object]]:
  cases = []
  for _ in range(300):
    trips = []
    vouchers: list[list[str]] = []
    drivers: list[list[str]] = []
    for i in range(rng.randint(0, 8)):
      entry = f"je-{i}" if rng.random() < 0.5 else None
      employee = f"emp-{i}" if rng.random() < 0.5 else None
      if entry and rng.random() < 0.8:
        vouchers.append([entry, f"A{rng.randint(1, 500)}"])
      if employee and rng.random() < 0.8:
        drivers.append([employee, rng.choice(["Anna Andersson", "Bo =Berg", 'Ce "Ce"'])])
      trips.append(
        {
          "trip_date": f"2026-0{rng.randint(1, 9)}-1{rng.randint(0, 9)}",
          "employee_id": employee,
          "vehicle_type": rng.choice(VEHICLES),
          "vehicle_registration": rng.choice([None, "ABC123", "=HYPERLINK"]),
          "odometer_start": rng.choice([None, 1000, 0]),
          "odometer_end": rng.choice([None, 1032, 5]),
          "distance_km": _distance(rng),
          "from_location": rng.choice(_TEXTS),
          "to_location": rng.choice(_TEXTS),
          "purpose": rng.choice(_TEXTS),
          "visited": rng.choice([None, *_TEXTS]),
          "is_round_trip": rng.random() < 0.5,
          "status": rng.choice(["draft", "booked"]),
          "journal_entry_id": entry,
        }
      )
    cases.append({"args": [trips, {"$map": vouchers}, {"$map": drivers}]})
  return cases


def record(module: str, export: str, cases: list[dict[str, object]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(SEED)
  record("src/lib/mileage/mileage-service.ts", "summarizeTrips", summarize_cases(rng), "summarize_trips")
  record("src/lib/mileage/csv-export.ts", "mileageTripsToCsv", csv_cases(rng), "mileage_trips_to_csv")


if __name__ == "__main__":
  sys.exit(main())
