"""Port of src/lib/extensions/__tests__/validation.test.ts (38 cases).

The Luhn check is purchasing's (api.payment_files, still a PortStub): its TS translation stands in while the stub
raises (fake_while_stubbed), so the cases run the real port once purchasing lands.
"""

from datetime import UTC, datetime

import pytest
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
