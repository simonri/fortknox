"""Parity of src/lib/dates/iso.ts at the f55bc8614 pin (docs/port/tools/parity/record_platform_dates.py)."""

from decimal import Decimal
from typing import Any

from api.common.dates import (
  add_months_iso,
  bank_booking_day,
  end_of_day_iso_stockholm,
  previous_month_end_iso,
  stockholm_wall_time_to_utc,
  today_iso_stockholm,
)


def _number(x: Any) -> float:
  return float(x) if isinstance(x, Decimal) else x


def test_add_months_iso_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/add_months_iso.expected.json.gz")
  assert len(fixture.cases) == 2_000
  assert_parity(lambda iso, months: add_months_iso(iso, _number(months)), fixture)


def test_bank_booking_day_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/bank_booking_day.expected.json.gz")
  assert len(fixture.cases) == 3_000
  assert_parity(bank_booking_day, fixture)


def test_today_iso_stockholm_matches_intl(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/today_iso_stockholm.expected.json.gz")
  assert len(fixture.cases) == 2_000
  assert_parity(today_iso_stockholm, fixture)


def test_stockholm_wall_time_to_utc_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/stockholm_wall_time.expected.json.gz")
  assert len(fixture.cases) == 2_000
  assert_parity(stockholm_wall_time_to_utc, fixture)


def test_end_of_day_iso_stockholm_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/end_of_day_stockholm.expected.json.gz")
  assert len(fixture.cases) == 1_500
  assert_parity(end_of_day_iso_stockholm, fixture)


def test_previous_month_end_iso_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/previous_month_end.expected.json.gz")
  assert len(fixture.cases) == 1_500
  assert_parity(previous_month_end_iso, fixture)
