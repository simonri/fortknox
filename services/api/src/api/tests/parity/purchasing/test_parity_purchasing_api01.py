"""Parity of purchasing.api.01's early ports with Accounted (recorded by docs/port/tools/parity/record_purchasing_api01.py):
lib/mileage/mileage-service.ts summarizeTrips (the milersättning verifikat amounts) and lib/mileage/csv-export.ts
mileageTripsToCsv (the körjournal underlag)."""

from typing import Any

from api.expenses.mileage_csv import mileage_trips_to_csv
from api.expenses.mileage_service import summarize_trips
from api.money import from_double


def _json_numbers(value: Any) -> Any:
  """The port answers JSON-ready doubles; as the wire carries them (shortest digits) for the exact compare."""
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, list):
    return [_json_numbers(v) for v in value]
  if isinstance(value, dict):
    return {k: _json_numbers(v) for k, v in value.items()}
  return value


def test_summarize_trips_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda trips, config: _json_numbers(summarize_trips(trips, config)), parity_fixture("purchasing/summarize_trips.expected.json.gz"))


def test_mileage_trips_to_csv_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda trips, vouchers, drivers: mileage_trips_to_csv(trips, dict(vouchers), dict(drivers)),
    parity_fixture("purchasing/mileage_trips_to_csv.expected.json.gz"),
  )
