"""The balance date of the AR and AP ledgers, checked once for every door (port of src/lib/reports/ledger-as-of.ts and
ledger-as-of-refusal.ts).

The ledgers age every open invoice against this date, so a date that does not exist is no harmless default: "2025-02-30"
gave an empty ledger, and a string that is no date at all put every invoice in the 90+ bucket.
"""

import re
from datetime import date, datetime
from typing import Any

from fastapi.responses import JSONResponse

from api.common.dates import stockholm_year_month
from api.common.errors import error_response_from_code
from api.logging import Logger

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _refused(message: str, message_sv: str) -> dict[str, Any]:
  return {"ok": False, "message": message, "messageSv": message_sv}


def parse_ledger_as_of_date(value: Any, now: datetime | None = None) -> dict[str, Any]:
  """parseLedgerAsOfDate: {ok: True, asOfDate} (None is today, the generators' default) or {ok: False, message,
  messageSv}. A present value must be YYYY-MM-DD, a real calendar date, from 2000 to next year (Stockholm)."""
  if value is None or value == "":
    return {"ok": True, "asOfDate": None}
  if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
    return _refused("Expected YYYY-MM-DD.", "Ange datumet som ÅÅÅÅ-MM-DD.")
  year = int(value[:4])
  if year > 0:  # JS has a year 0, which is out of range below; Python's date does not
    try:
      date.fromisoformat(value)
    except ValueError:
      return _refused("Not a valid calendar date.", "Datumet finns inte i kalendern.")
  max_year = stockholm_year_month(now)["year"] + 1
  if not 2000 <= year <= max_year:
    return _refused(f"Year out of supported range. Accepted: 2000 to {max_year}.", f"Året måste ligga mellan 2000 och {max_year}.")
  return {"ok": True, "asOfDate": value}


def ledger_as_of_refusal(refused: dict[str, Any], log: Logger, request_id: str) -> JSONResponse:
  """A dashboard route's answer to a date parse_ledger_as_of_date refused: 400 in the check's own words."""
  return error_response_from_code(
    "VALIDATION_ERROR",
    log,
    request_id=request_id,
    message_sv=refused["messageSv"],
    message_en=refused["message"],
    details={"field": "as_of_date"},
  )
