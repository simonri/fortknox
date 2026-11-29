"""Port of src/lib/mileage/__tests__/csv-export.test.ts (purchasing.api.04) over api.expenses.mileage_csv."""

from typing import Any

from api.expenses.mileage_csv import mileage_trips_to_csv


def trip(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "trip-1",
    "company_id": "company-1",
    "user_id": "user-1",
    "employee_id": None,
    "trip_date": "2026-05-10",
    "vehicle_type": "own_car",
    "vehicle_registration": "ABC123",
    "odometer_start": 1000,
    "odometer_end": 1032,
    "distance_km": 32.3,
    "from_location": "Kontoret",
    "to_location": "Kunden",
    "purpose": "Kundbesök",
    "visited": None,
    "is_round_trip": False,
    "status": "draft",
    "journal_entry_id": None,
    "salary_run_id": None,
    "notes": None,
    "created_via": "manual",
    "created_at": "2026-05-10T00:00:00Z",
    "updated_at": "2026-05-10T00:00:00Z",
    **overrides,
  }


class TestMileageTripsToCsv:
  def test_starts_with_a_utf8_bom_and_the_swedish_header_row(self) -> None:
    csv = mileage_trips_to_csv([])
    assert ord(csv[0]) == 0xFEFF
    assert "Datum;Förare;Fordon;Registreringsnummer" in csv

  def test_renders_decimal_comma_odometer_readings_and_status_labels(self) -> None:
    row = mileage_trips_to_csv([trip()]).split("\r\n")[1]
    assert "2026-05-10;;Egen bil;ABC123;1000;1032;32,3;Kontoret;Kunden" in row
    assert "Utkast" in row

  def test_names_the_driver_for_employee_attributed_trips(self) -> None:
    csv = mileage_trips_to_csv([trip(employee_id="emp-1")], {}, {"emp-1": "Anna Andersson"})
    assert "2026-05-10;Anna Andersson;Egen bil" in csv.split("\r\n")[1]

  def test_neutralizes_formula_injection_triggers_in_user_text(self) -> None:
    row = mileage_trips_to_csv([trip(purpose='=HYPERLINK("http://evil","x")', from_location="+SUM(A1)", visited="@cmd")]).split("\r\n")[1]
    assert "'=HYPERLINK" in row
    assert "'+SUM(A1)" in row
    assert "'@cmd" in row

  def test_quotes_fields_containing_separators_and_escapes_quotes(self) -> None:
    csv = mileage_trips_to_csv([trip(purpose="Möte; leverans", visited='Firma "AB"')])
    assert '"Möte; leverans"' in csv
    assert '"Firma ""AB"""' in csv

  def test_maps_journal_entry_ids_to_voucher_labels_for_booked_trips(self) -> None:
    row = mileage_trips_to_csv([trip(status="booked", journal_entry_id="je-1")], {"je-1": "A42"}).split("\r\n")[1]
    assert "Bokförd;A42" in row
