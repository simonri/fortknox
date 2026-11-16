"""Port of src/lib/extensions/__tests__/validation.test.ts (38 cases).

The Luhn check is purchasing's (api.payment_files, still a PortStub): its TS translation stands in while the stub
raises (fake_while_stubbed), so the cases run the real port once purchasing lands.
"""

import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from api.integrations import validation
from api.integrations.js_date import js_date_ms, js_end_of_local_day_ms
from api.integrations.validation import (
  validate_date_not_future,
  validate_max_number,
  validate_non_negative_number,
  validate_positive_number,
  validate_required,
  validate_swedish_personal_number,
)
from api.payment_files import service as payment_files_service
from api.tests.tenancy.conftest import fake_while_stubbed
from api.tests.tenancy.owner_fakes import luhn_validate


@pytest.fixture(autouse=True)
def _luhn(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, payment_files_service, "luhn_validate", luhn_validate, "18")


class TestValidateSwedishPersonalNumber:
  def test_accepts_a_valid_personal_number_with_dash(self) -> None:
    # 811228-9874 is a valid test number (Luhn passes)
    assert validate_swedish_personal_number("19811228-9874") is None

  def test_accepts_a_valid_personal_number_without_dash(self) -> None:
    assert validate_swedish_personal_number("198112289874") is None

  def test_rejects_empty_string(self) -> None:
    assert validate_swedish_personal_number("") == "Personnummer kravs"

  def test_rejects_too_short_input(self) -> None:
    assert validate_swedish_personal_number("19811228") == "Format: YYYYMMDD-XXXX (12 siffror)"

  def test_rejects_too_long_input(self) -> None:
    assert validate_swedish_personal_number("198112289874555") == "Format: YYYYMMDD-XXXX (12 siffror)"

  def test_rejects_non_numeric_characters(self) -> None:
    assert validate_swedish_personal_number("19811228ABCD") == "Format: YYYYMMDD-XXXX (12 siffror)"

  def test_rejects_invalid_month(self) -> None:
    assert validate_swedish_personal_number("199913011234") == "Ogiltig månad"

  def test_rejects_month_00(self) -> None:
    assert validate_swedish_personal_number("199900011234") == "Ogiltig månad"

  def test_rejects_invalid_day(self) -> None:
    assert validate_swedish_personal_number("199901321234") == "Ogiltig dag"

  def test_rejects_day_00(self) -> None:
    assert validate_swedish_personal_number("199901001234") == "Ogiltig dag"

  def test_rejects_year_before_1900(self) -> None:
    assert validate_swedish_personal_number("189901011234") == "Ogiltigt år"

  def test_rejects_future_year(self) -> None:
    future_year = datetime.now().year + 1
    assert validate_swedish_personal_number(f"{future_year}01011234") == "Ogiltigt år"

  def test_rejects_invalid_luhn_checksum(self) -> None:
    # Change last digit to break checksum
    assert validate_swedish_personal_number("19811228-9875") == "Ogiltig kontrollsiffra"

  def test_handles_spaces_in_input(self) -> None:
    assert validate_swedish_personal_number("1981 1228 9874") is None

  # /[-\s]/g is JS whitespace (recorded from node): U+001C..U+001F and U+0085 stay, U+FEFF goes.
  @pytest.mark.parametrize("separator", ["\x1c", "\x1f", "\x85"])
  def test_keeps_characters_python_but_not_js_counts_as_whitespace(self, separator: str) -> None:
    assert validate_swedish_personal_number(f"19811228{separator}9874") == "Format: YYYYMMDD-XXXX (12 siffror)"

  @pytest.mark.parametrize("separator", ["\ufeff", "\u00a0", "\u2028", "\u3000"])
  def test_strips_js_whitespace(self, separator: str) -> None:
    assert validate_swedish_personal_number(f"19811228{separator}9874") is None


class TestValidatePositiveNumber:
  def test_returns_none_for_positive_number(self) -> None:
    assert validate_positive_number(5) is None

  def test_returns_none_for_positive_string_number(self) -> None:
    assert validate_positive_number("42.5") is None

  def test_rejects_zero(self) -> None:
    assert validate_positive_number(0) == "Varde maste vara storre an 0"

  def test_rejects_negative_number(self) -> None:
    assert validate_positive_number(-3) == "Varde maste vara storre an 0"

  def test_rejects_nan_string(self) -> None:
    assert validate_positive_number("abc") == "Varde maste vara storre an 0"


class TestValidateNonNegativeNumber:
  def test_returns_none_for_positive_number(self) -> None:
    assert validate_non_negative_number(5) is None

  def test_returns_none_for_zero(self) -> None:
    assert validate_non_negative_number(0) is None

  def test_rejects_negative_number(self) -> None:
    assert validate_non_negative_number(-1) == "Varde kan inte vara negativt"

  def test_rejects_nan_string(self) -> None:
    assert validate_non_negative_number("xyz") == "Varde kan inte vara negativt"


class TestValidateMaxNumber:
  def test_returns_none_when_value_is_under_max(self) -> None:
    assert validate_max_number(5, 10) is None

  def test_returns_none_when_value_equals_max(self) -> None:
    assert validate_max_number(10, 10) is None

  def test_rejects_when_value_exceeds_max(self) -> None:
    assert validate_max_number(15, 10) == "Varde kan inte overskrida 10"

  def test_rejects_nan_input(self) -> None:
    assert validate_max_number("abc", 10) == "Ogiltigt varde"

  def test_works_with_string_numbers(self) -> None:
    assert validate_max_number("8", 10) is None


class TestValidateRequired:
  def test_returns_none_for_non_empty_string(self) -> None:
    assert validate_required("hello") is None

  def test_returns_none_for_number(self) -> None:
    assert validate_required(42) is None

  def test_returns_none_for_zero(self) -> None:
    assert validate_required(0) is None

  def test_rejects_empty_string(self) -> None:
    assert validate_required("") == "Obligatoriskt falt"

  def test_rejects_undefined(self) -> None:
    # undefined and null are both None here
    assert validate_required(None) == "Obligatoriskt falt"

  def test_rejects_null(self) -> None:
    assert validate_required(None) == "Obligatoriskt falt"


class TestValidateDateNotFuture:
  def test_returns_none_for_past_date(self) -> None:
    assert validate_date_not_future("2020-01-01") is None

  def test_returns_none_for_today(self) -> None:
    today = datetime.now(UTC).date().isoformat()  # new Date().toISOString().slice(0, 10)
    assert validate_date_not_future(today) is None

  def test_rejects_future_date(self) -> None:
    assert validate_date_not_future("2099-01-01") == "Datum kan inte vara i framtiden"

  def test_rejects_empty_string(self) -> None:
    assert validate_date_not_future("") == "Datum kravs"

  # `new Date(dateStr)` is V8's parser: its legacy forms are dates (local time), and compact or other basic-format
  # ISO strings that datetime.fromisoformat would read are Invalid Dates, which compare false (null).
  @pytest.mark.parametrize("date_str", ["2099/01/01", "Jan 1 2099", "2099-1-1", "1/2/2099"])
  def test_rejects_future_dates_in_v8_legacy_forms(self, date_str: str) -> None:
    assert validate_date_not_future(date_str) == "Datum kan inte vara i framtiden"

  @pytest.mark.parametrize("date_str", ["2020/01/01", "1/2/2020", "Jan 1 2020"])
  def test_accepts_past_dates_in_v8_legacy_forms(self, date_str: str) -> None:
    assert validate_date_not_future(date_str) is None

  @pytest.mark.parametrize("date_str", ["20990101", "20990101T100000", "2099-01-01T10:00:00+02", "2099-W01-1"])
  def test_v8_invalid_dates_are_not_in_the_future(self, date_str: str) -> None:
    assert validate_date_not_future(date_str) is None


@pytest.fixture
def stockholm() -> Iterator[None]:
  previous = os.environ.get("TZ")
  os.environ["TZ"] = "Europe/Stockholm"
  time.tzset()
  try:
    yield
  finally:
    if previous is None:
      del os.environ["TZ"]
    else:
      os.environ["TZ"] = previous
    time.tzset()


def _freeze_now(monkeypatch: pytest.MonkeyPatch, iso: str) -> None:
  instant = int(datetime.fromisoformat(iso).timestamp() * 1000)
  monkeypatch.setattr(validation, "_now_ms", lambda: instant)


# today.setHours(23, 59, 59, 999) on a DST changeover day takes the offset in force at 23:59 local, not now's.
# Expected values recorded from node 26 with TZ=Europe/Stockholm.
@pytest.mark.usefixtures("stockholm")
class TestEndOfTodayOnDstChangeoverDays:
  @pytest.mark.parametrize(
    ("now", "end_of_day"),
    [("2026-10-24T23:30:00+00:00", 1792969199999), ("2026-03-29T00:30:00+00:00", 1774821599999)],
  )
  def test_end_of_local_day_matches_set_hours(self, now: str, end_of_day: int) -> None:
    assert js_end_of_local_day_ms(int(datetime.fromisoformat(now).timestamp() * 1000)) == end_of_day

  @pytest.mark.parametrize(
    ("date_str", "expected"),
    [
      ("2026-10-25T23:30", None),
      ("2026-10-25T22:59:59.999Z", None),
      ("2026-10-25T23:00:00Z", "Datum kan inte vara i framtiden"),
    ],
  )
  def test_autumn_changeover_day(self, monkeypatch: pytest.MonkeyPatch, date_str: str, expected: str | None) -> None:
    _freeze_now(monkeypatch, "2026-10-24T23:30:00+00:00")  # 01:30 CEST, before the clocks go back
    assert validate_date_not_future(date_str) == expected

  @pytest.mark.parametrize(
    ("date_str", "expected"),
    [("2026-03-29T21:59:59.999Z", None), ("2026-03-29T22:30:00Z", "Datum kan inte vara i framtiden")],
  )
  def test_spring_changeover_day(self, monkeypatch: pytest.MonkeyPatch, date_str: str, expected: str | None) -> None:
    _freeze_now(monkeypatch, "2026-03-29T00:30:00+00:00")  # 01:30 CET, before the clocks go forward
    assert validate_date_not_future(date_str) == expected


# new Date(s).getTime() recorded from node 26, for inputs whose result does not depend on the server's time zone.
@pytest.mark.parametrize(
  ("text", "expected"),
  [
    ("20990101", None),
    ("20990101T100000", None),
    ("2099-01-01T10:00:00+02", None),
    ("2099-W01-1", None),
    ("275760-09-13T00:00:00.001Z", None),
    ("2099-01-01", 4070908800000),
    ("Mon, 01 Jan 2099 00:00:00 GMT", 4070908800000),
    ("1/2/2099 10:00 PM GMT+0200", 4071067200000),
    ("2099-01-01T24:00:00Z", 4070995200000),
    ("12/31/1999 23:59:59 UTC", 946684799000),
  ],
)
def test_js_date_ms_matches_v8(text: str, expected: int | None) -> None:
  assert js_date_ms(text) == expected
