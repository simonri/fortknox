"""Port of src/lib/dates/__tests__/iso.test.ts."""

import re
from datetime import datetime

from api.common.dates import add_days_iso, days_between_iso, to_iso_date, today_iso_stockholm


def _at(iso: str) -> datetime:
  return datetime.fromisoformat(iso.replace("Z", "+00:00"))


class TestTodayIsoStockholm:
  def test_rolls_over_to_the_next_swedish_calendar_day_before_utc_midnight_cest(self) -> None:
    assert today_iso_stockholm(_at("2026-06-30T22:30:00Z")) == "2026-07-01"

  def test_keeps_the_same_day_at_midday(self) -> None:
    assert today_iso_stockholm(_at("2026-01-15T12:00:00Z")) == "2026-01-15"

  def test_rolls_over_one_hour_later_in_winter_cet(self) -> None:
    assert today_iso_stockholm(_at("2026-01-15T22:30:00Z")) == "2026-01-15"
    assert today_iso_stockholm(_at("2026-01-15T23:30:00Z")) == "2026-01-16"

  def test_defaults_to_now_and_returns_a_yyyy_mm_dd_string(self) -> None:
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", today_iso_stockholm())


class TestUtcHelpers:
  def test_add_days_iso_is_pure_utc_arithmetic(self) -> None:
    assert add_days_iso("2026-02-28", 1) == "2026-03-01"
    assert add_days_iso("2026-03-29", 1) == "2026-03-30"
    assert add_days_iso("2026-01-01", -1) == "2025-12-31"

  def test_days_between_iso_is_signed(self) -> None:
    assert days_between_iso("2026-01-01", "2026-01-31") == 30
    assert days_between_iso("2026-01-31", "2026-01-01") == -30

  def test_to_iso_date_takes_the_utc_calendar_date_unlike_today_iso_stockholm(self) -> None:
    late = _at("2026-06-30T22:30:00Z")
    assert to_iso_date(late) == "2026-06-30"
    assert today_iso_stockholm(late) == "2026-07-01"
