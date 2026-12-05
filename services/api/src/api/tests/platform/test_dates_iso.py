"""Port of src/lib/dates/__tests__/iso.test.ts (at the f55bc8614 pin)."""

import math
import re
from datetime import datetime, timedelta
from typing import Any

import pytest
from api.common import dates
from api.common.dates import add_days_iso, days_between_iso, to_iso_date, today_iso_stockholm
from api.tests.port_manifest import behind_pin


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


class TestJsDateParsing:
  """Fortknox additions pinning `new Date(iso + 'T00:00:00Z')` as Node evaluates it."""

  @pytest.mark.parametrize("bad", ["garbage", "2026-1-5", " 2026-01-05", "2026-13-01", "2026-01-05T10:00", "-000000-01-01"])
  def test_days_between_iso_is_nan_for_an_invalid_date_instead_of_raising(self, bad: str) -> None:
    assert math.isnan(days_between_iso(bad, "2026-01-01"))
    assert math.isnan(days_between_iso("2026-01-01", bad))
    with pytest.raises(ValueError, match="Invalid time value"):
      add_days_iso(bad, 1)

  def test_takes_expanded_years_year_zero_and_partial_dates(self) -> None:
    assert days_between_iso("+002026-01-05", "2026-01-01") == -4
    assert add_days_iso("0000-01-01", -1) == "-000001-12"  # toISOString "-000001-12-31T..." sliced to 10 chars
    assert add_days_iso("0000-02-28", 1) == "0000-02-29"
    assert days_between_iso("2026", "2026-02") == 31

  def test_stops_at_the_date_range(self) -> None:
    assert days_between_iso("1970-01-01", "+275760-09-13") == 100_000_000
    assert math.isnan(days_between_iso("1970-01-01", "+275760-09-14"))
    with pytest.raises(ValueError):
      add_days_iso("+275760-09-13", 1)


# The f55bc8614 pin's cases: their subjects arrive with lib/dates/iso.ts at the pin (platform.delta.04), each a
# function of api.common.dates of the same name in snake_case. stockholm_wall_time_to_utc answers an aware UTC
# datetime (the TS Date), stockholm_year_month a {year, month} dict.
ISO_AT_PIN = behind_pin("files", "src/lib/dates/iso.ts", "hasEnded, bankBookingDay, addMonthsIso, the Stockholm wall-clock helpers, isPastDue")


def _pin(name: str) -> Any:
  return getattr(dates, name)


@ISO_AT_PIN
class TestHasEnded:
  def test_is_false_on_the_last_day_it_is_still_running(self) -> None:
    assert _pin("has_ended")("2026-12-31", "2026-12-31") is False

  def test_is_true_the_day_after(self) -> None:
    assert _pin("has_ended")("2026-12-31", "2027-01-01") is True

  def test_is_false_before_it(self) -> None:
    assert _pin("has_ended")("2026-12-31", "2026-12-30") is False


@ISO_AT_PIN
class TestBankBookingDay:
  def test_keeps_a_date_only_value_as_the_bank_wrote_it(self) -> None:
    day = _pin("bank_booking_day")
    assert day("2026-09-01") == "2026-09-01"
    assert day(" 2026-08-31 ") == "2026-08-31"

  def test_keeps_a_date_with_a_zone_and_a_local_date_time_on_the_day_written(self) -> None:
    day = _pin("bank_booking_day")
    assert day("2026-01-05+01:00") == "2026-01-05"
    assert day("2026-01-05Z") == "2026-01-05"
    assert day("2026-09-01T00:01:00") == "2026-09-01"
    assert day("2026-09-01 00:01") == "2026-09-01"

  def test_dates_00_01_on_1_september_in_stockholm_on_1_september_however_the_instant_is_written_summer(self) -> None:
    day = _pin("bank_booking_day")
    assert day("2026-08-31T22:01:00Z") == "2026-09-01"
    assert day("2026-08-31T22:01:00.000+00:00") == "2026-09-01"
    assert day("2026-09-01T00:01:00+02:00") == "2026-09-01"
    assert day("2026-08-31T23:01:00+0100") == "2026-09-01"
    assert day("2026-08-31T22:01+00") == "2026-09-01"
    # One minute before midnight in Stockholm is still the last of August.
    assert day("2026-08-31T21:59:00Z") == "2026-08-31"

  def test_moves_to_the_next_day_one_hour_later_in_winter(self) -> None:
    day = _pin("bank_booking_day")
    assert day("2026-11-15T23:01:00Z") == "2026-11-16"
    assert day("2026-11-15T22:59:00Z") == "2026-11-15"
    assert day("2026-11-16T00:01:00+01:00") == "2026-11-16"
    assert day("2026-01-02T00:00:00.000+01:00") == "2026-01-02"

  def test_reads_the_offset_in_force_on_the_day_clocks_change(self) -> None:
    day = _pin("bank_booking_day")
    # 01:30 CET on 29 March, half an hour before summer time.
    assert day("2026-03-29T00:30:00Z") == "2026-03-29"
    # 00:30 CEST on 25 October, before the clocks go back.
    assert day("2026-10-24T22:30:00Z") == "2026-10-25"

  def test_is_null_for_a_value_that_does_not_start_with_a_real_date(self) -> None:
    day = _pin("bank_booking_day")
    assert day(None) is None
    assert day("") is None
    assert day("31/08/2026") is None
    assert day("2026-02-31") is None


@ISO_AT_PIN
class TestUtcHelpersAtPin:
  def test_add_months_iso_clamps_to_the_last_day_of_the_target_month(self) -> None:
    add_months = _pin("add_months_iso")
    assert add_months("2026-03-31", -1) == "2026-02-28"
    assert add_months("2028-02-29", -12) == "2027-02-28"
    assert add_months("2026-01-16", -12) == "2025-01-16"
    assert add_months("2026-11-30", 3) == "2027-02-28"
    assert add_months("2026-07-02", 12) == "2027-07-02"


@ISO_AT_PIN
class TestEndOfDayIsoStockholm:
  def test_ends_a_summer_day_at_21_59_59z_and_a_winter_day_at_22_59_59z(self) -> None:
    end = _pin("end_of_day_iso_stockholm")
    assert end("2027-04-10") == "2027-04-10T21:59:59Z"
    assert end("2027-01-15") == "2027-01-15T22:59:59Z"

  def test_handles_the_clock_change_days_themselves(self) -> None:
    end = _pin("end_of_day_iso_stockholm")
    assert end("2027-03-28") == "2027-03-28T21:59:59Z"
    assert end("2027-10-31") == "2027-10-31T22:59:59Z"
    assert end("2027-03-27") == "2027-03-27T22:59:59Z"

  def test_is_still_inside_the_swedish_day_it_names(self) -> None:
    end = _at(_pin("end_of_day_iso_stockholm")("2027-04-10"))
    assert today_iso_stockholm(end) == "2027-04-10"
    assert today_iso_stockholm(end + timedelta(seconds=1)) == "2027-04-11"


@ISO_AT_PIN
class TestStockholmWallTimeToUtc:
  def test_reads_a_swedish_wall_clock_time_in_winter_and_in_summer(self) -> None:
    to_utc = _pin("stockholm_wall_time_to_utc")
    assert to_utc("2027-02-12", "09:00") == _at("2027-02-12T08:00:00Z")
    assert to_utc("2027-06-30", "09:00") == _at("2027-06-30T07:00:00Z")
    assert to_utc("2027-02-12", "14:30:00") == _at("2027-02-12T13:30:00Z")

  def test_lands_right_on_the_days_the_clocks_change(self) -> None:
    to_utc = _pin("stockholm_wall_time_to_utc")
    # Summer time starts 2027-03-28 at 02:00 local, ends 2027-10-31 at 03:00 local.
    assert to_utc("2027-03-28", "09:00") == _at("2027-03-28T07:00:00Z")
    assert to_utc("2027-10-31", "09:00") == _at("2027-10-31T08:00:00Z")


@ISO_AT_PIN
class TestStockholmYearMonth:
  def test_is_the_swedish_year_and_month_not_the_utc_ones(self) -> None:
    year_month = _pin("stockholm_year_month")
    assert year_month(_at("2026-12-31T23:30:00Z")) == {"year": 2027, "month": 1}
    assert year_month(_at("2026-06-30T22:30:00Z")) == {"year": 2026, "month": 7}
    assert year_month(_at("2026-06-30T21:30:00Z")) == {"year": 2026, "month": 6}


@ISO_AT_PIN
class TestPreviousMonthEndIso:
  def test_is_the_last_day_of_the_month_before_across_a_year_and_a_leap_day(self) -> None:
    previous = _pin("previous_month_end_iso")
    assert previous("2027-01-01") == "2026-12-31"
    assert previous("2028-03-15") == "2028-02-29"
    assert previous("2026-11-30") == "2026-10-31"


@ISO_AT_PIN
class TestIsPastDueAndDaysPastDue:
  def test_the_due_date_itself_is_on_time_the_day_after_is_day_one(self) -> None:
    is_past_due, days_past_due = _pin("is_past_due"), _pin("days_past_due")
    assert is_past_due("2026-11-02", "2026-11-01") is False
    assert is_past_due("2026-11-02", "2026-11-02") is False
    assert is_past_due("2026-11-02", "2026-11-03") is True
    assert days_past_due("2026-11-02", "2026-11-01") == 0
    assert days_past_due("2026-11-02", "2026-11-02") == 0
    assert days_past_due("2026-11-02", "2026-11-03") == 1
    assert days_past_due("2026-11-02", "2026-12-03") == 31
