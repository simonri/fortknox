"""Port of src/lib/salary/__tests__/vacation-pay-rate.test.ts (19 cases): the statutory floor per entitlement
(Semesterlagen 16 b §), the kollektivavtal rate above it (2 a §), and the form's percentage conversion.

The 11 cases of vacationDaysFromInput and the semestertillägg field are in apps/web/src/lib/salary/vacation-pay-rate.test.ts:
only the web forms call those helpers, so only the web copy has them."""

import math

from api.salary.vacation_pay_rate import (
  resolve_vacation_pay_rate,
  statutory_vacation_pay_rate,
  vacation_pay_rate_from_percent_input,
  vacation_pay_rate_to_percent,
)


class TestStatutoryVacationPayRate:
  def test_is_12_percent_up_to_29_days_and_14_4_percent_from_30_days(self) -> None:
    assert statutory_vacation_pay_rate(25) == 0.12
    assert statutory_vacation_pay_rate(29) == 0.12
    assert statutory_vacation_pay_rate(30) == 0.144
    assert statutory_vacation_pay_rate(35) == 0.144


class TestResolveVacationPayRate:
  def test_falls_back_to_the_statutory_rate_when_no_kollektivavtal_rate_is_set(self) -> None:
    # null and undefined are both None here.
    assert resolve_vacation_pay_rate(25, None) == 0.12
    assert resolve_vacation_pay_rate(30, None) == 0.144

  def test_uses_the_kollektivavtal_rate_when_it_is_above_the_statutory_rate_for_the_entitlement(self) -> None:
    assert resolve_vacation_pay_rate(25, 0.135) == 0.135
    assert resolve_vacation_pay_rate(30, 0.15) == 0.15

  def test_never_goes_below_the_statutory_floor_for_the_entitlement(self) -> None:
    # 30 days: the statutory rate is 14.4 %, so a 13.5 % CBA rate is too low.
    assert resolve_vacation_pay_rate(30, 0.135) == 0.144
    assert resolve_vacation_pay_rate(30, 0.144) == 0.144
    # Equal to the floor is the floor.
    assert resolve_vacation_pay_rate(25, 0.12) == 0.12

  def test_ignores_zero_nan_and_non_numeric_overrides(self) -> None:
    assert resolve_vacation_pay_rate(25, 0) == 0.12
    assert resolve_vacation_pay_rate(25, math.nan) == 0.12
    assert resolve_vacation_pay_rate(25, "0.135") == 0.12


class TestFormConversion:
  def test_parses_a_swedish_or_english_decimal_percentage_into_a_fraction(self) -> None:
    assert vacation_pay_rate_from_percent_input("13,5") == 0.135
    assert vacation_pay_rate_from_percent_input("13.5") == 0.135
    assert vacation_pay_rate_from_percent_input(" 13 ") == 0.13
    assert vacation_pay_rate_from_percent_input("13.25") == 0.1325

  def test_treats_empty_missing_and_garbage_input_as_statutory_none(self) -> None:
    assert vacation_pay_rate_from_percent_input("") is None
    assert vacation_pay_rate_from_percent_input(None) is None
    assert vacation_pay_rate_from_percent_input("abc") is None

  def test_round_trips_a_stored_fraction_back_to_the_percentage_the_user_typed(self) -> None:
    assert vacation_pay_rate_to_percent(0.135) == 13.5
    assert vacation_pay_rate_to_percent(0.12) == 12
    assert vacation_pay_rate_to_percent(None) == ""
    assert vacation_pay_rate_to_percent(vacation_pay_rate_from_percent_input("13,5")) == 13.5
