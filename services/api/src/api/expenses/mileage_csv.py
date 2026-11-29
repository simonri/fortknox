"""Körjournal CSV export for Skatteverket audit purposes: port of src/lib/mileage/csv-export.ts (ported early by
purchasing.api.01 for GET /mileage/export).

Column labels are statutory-adjacent Swedish terms and stay Swedish in both locales (same policy as SIE/INK2 exports).
Semicolon-separated with a UTF-8 BOM so Swedish Excel opens it correctly.
"""

import re
from collections.abc import Mapping
from typing import Any

HEADERS = (
  "Datum",
  "Förare",
  "Fordon",
  "Registreringsnummer",
  "Mätarställning start",
  "Mätarställning slut",
  "Antal km",
  "Från",
  "Till",
  "Ärende",
  "Besökt (kund/plats)",
  "Tur och retur",
  "Status",
  "Verifikat",
)

VEHICLE_LABELS = {
  "own_car": "Egen bil",
  "company_car_fossil": "Förmånsbil (bensin/diesel)",
  "company_car_electric": "Förmånsbil (el)",
}

_FORMULA = re.compile(r"^[=+@\t\r-]")
_QUOTE = re.compile(r'[";\n\r]')


def _js_string(value: Any) -> str:
  """`String(value)` of a JSON value (an integral number without a fraction)."""
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, float) and value == int(value):
    return str(int(value))
  return str(value)


def csv_field(value: Any) -> str:
  if value is None or value == "":
    return ""
  text = _js_string(value)
  # Formula-injection guard (OWASP CSV injection): neutralize with a leading apostrophe.
  if _FORMULA.match(text):
    text = f"'{text}"
  if _QUOTE.search(text):
    return '"' + text.replace('"', '""') + '"'
  return text


def mileage_trips_to_csv(
  trips: list[Mapping[str, Any]], voucher_labels: Mapping[str, str] | None = None, driver_labels: Mapping[str, str] | None = None
) -> str:
  vouchers = voucher_labels or {}
  drivers = driver_labels or {}
  rows = []
  for trip in trips:
    fields = [
      trip["trip_date"],
      drivers.get(trip["employee_id"], "") if trip.get("employee_id") else "",
      VEHICLE_LABELS[trip["vehicle_type"]],
      trip.get("vehicle_registration"),
      trip.get("odometer_start"),
      trip.get("odometer_end"),
      # Swedish decimal comma for Excel (String.replace: the first '.').
      _js_string(trip["distance_km"]).replace(".", ",", 1),
      trip["from_location"],
      trip["to_location"],
      trip["purpose"],
      trip.get("visited"),
      "Ja" if trip.get("is_round_trip") else "Nej",
      "Bokförd" if trip["status"] == "booked" else "Utkast",
      vouchers.get(trip["journal_entry_id"], "") if trip.get("journal_entry_id") else "",
    ]
    rows.append(";".join(csv_field(f) for f in fields))
  return "﻿" + "\r\n".join([";".join(HEADERS), *rows]) + "\r\n"
