"""Port of src/lib/reports/__tests__/ledger-as-of.test.ts (5 cases). An offset datetime, a compact date and the like are also run
against Node by reports/ledger_as_of.expected.json.gz."""

from datetime import UTC, datetime
from typing import Any

import pytest
from api.reports.ledger_as_of import parse_ledger_as_of_date

NOW = datetime(2026, 10, 13, 12, tzinfo=UTC)


@pytest.mark.parametrize("value", [None, ""])
def test_reads_no_date_as_today(value: Any) -> None:
  assert parse_ledger_as_of_date(value, NOW) == {"ok": True, "asOfDate": None}


@pytest.mark.parametrize("value", ["2026-09-30", "2000-01-01", "2027-12-31", "2024-02-29"])
def test_accepts_a_real_date(value: str) -> None:
  assert parse_ledger_as_of_date(value, NOW) == {"ok": True, "asOfDate": value}


@pytest.mark.parametrize("value", ["garbage", "2026-9-30", "20260930", "2026-09-30T00:00:00Z", 20260930, {"date": "2026-09-30"}])
def test_refuses_what_is_not_an_iso_date(value: Any) -> None:
  found = parse_ledger_as_of_date(value, NOW)
  assert (found["ok"], found["message"]) == (False, "Expected YYYY-MM-DD.")


@pytest.mark.parametrize("value", ["2025-02-30", "2026-13-01", "2025-02-29", "2026-04-31"])
def test_refuses_an_impossible_date(value: str) -> None:
  # "2025-02-30" used to reach the generator and answer an empty ledger.
  assert parse_ledger_as_of_date(value, NOW) == {"ok": False, "message": "Not a valid calendar date.", "messageSv": "Datumet finns inte i kalendern."}


@pytest.mark.parametrize("value", ["1999-12-31", "2028-01-01", "9999-12-31"])
def test_refuses_a_year_outside_2000_to_next_year(value: str) -> None:
  assert parse_ledger_as_of_date(value, NOW) == {
    "ok": False,
    "message": "Year out of supported range. Accepted: 2000 to 2027.",
    "messageSv": "Året måste ligga mellan 2000 och 2027.",
  }
