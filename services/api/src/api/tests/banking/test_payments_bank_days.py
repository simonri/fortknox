"""Port of src/lib/payments/__tests__/bank-days.test.ts (10 cases): api.transactions.payments.bank_days over the holiday
calendar api.tax.swedish_holidays."""

import pytest
from api.transactions.payments.bank_days import (
  bank_day_on_or_before_iso,
  earliest_execution_date_iso,
  execution_date_for,
  next_bank_day_iso,
  previous_bank_day_iso,
)


class TestNextBankDayIso:
  def test_keeps_a_banking_day_and_moves_a_weekend_to_monday(self) -> None:
    assert next_bank_day_iso("2026-10-09") == "2026-10-09"  # Friday
    assert next_bank_day_iso("2026-10-10") == "2026-10-12"  # Saturday
    assert next_bank_day_iso("2026-10-11") == "2026-10-12"  # Sunday

  def test_skips_a_swedish_holiday(self) -> None:
    assert next_bank_day_iso("2027-01-01") == "2027-01-04"  # Nyårsdagen is a Friday
    assert next_bank_day_iso("2026-12-25") == "2026-12-28"  # Juldagen, then annandag jul and a weekend


class TestBankDayOnOrBeforeIso:
  def test_keeps_a_banking_day_and_moves_a_weekend_or_holiday_back_to_the_banking_day_before(self) -> None:
    assert bank_day_on_or_before_iso("2026-11-06") == "2026-11-06"  # Friday
    assert bank_day_on_or_before_iso("2026-11-07") == "2026-11-06"  # Saturday
    assert bank_day_on_or_before_iso("2026-11-08") == "2026-11-06"  # Sunday
    assert bank_day_on_or_before_iso("2027-01-01") == "2026-12-30"  # Nyårsdagen, after nyårsafton


class TestEarliestExecutionDateIso:
  def test_is_the_first_banking_day_strictly_after_today_the_provider_never_takes_today(self) -> None:
    assert earliest_execution_date_iso("2026-10-12") == "2026-10-13"  # Monday: Tuesday
    assert earliest_execution_date_iso("2026-10-09") == "2026-10-12"  # Friday: Monday
    assert earliest_execution_date_iso("2026-10-11") == "2026-10-12"  # Sunday: Monday

  def test_skips_swedish_holidays(self) -> None:
    # Thursday before Easter 2026: långfredagen, the weekend and annandag påsk.
    assert earliest_execution_date_iso("2026-04-02") == "2026-04-07"
    assert earliest_execution_date_iso("2026-12-23") == "2026-12-28"  # julafton through the weekend


class TestExecutionDateFor:
  def test_keeps_a_banking_day_that_is_far_enough_ahead(self) -> None:
    assert execution_date_for("2026-10-20", "2026-10-12") == "2026-10-20"
    assert execution_date_for("2026-10-13", "2026-10-12") == "2026-10-13"

  def test_moves_today_a_passed_day_and_a_non_banking_day_to_the_earliest_day_the_bank_takes(self) -> None:
    assert execution_date_for("2026-10-12", "2026-10-12") == "2026-10-13"  # due today
    assert execution_date_for("2026-10-01", "2026-10-12") == "2026-10-13"  # overdue
    assert execution_date_for("2026-10-10", "2026-10-09") == "2026-10-12"  # Saturday, asked on Friday
    assert execution_date_for("2026-10-17", "2026-10-12") == "2026-10-19"  # a Saturday ahead


class TestPreviousBankDayIso:
  def test_is_the_banking_day_strictly_before_across_a_weekend(self) -> None:
    assert previous_bank_day_iso("2026-10-14") == "2026-10-13"  # Wednesday: Tuesday
    assert previous_bank_day_iso("2026-10-12") == "2026-10-09"  # Monday: Friday
    assert previous_bank_day_iso("2026-10-11") == "2026-10-09"  # Sunday: Friday

  def test_skips_swedish_holidays(self) -> None:
    # Tuesday after Easter 2026: annandag påsk, the weekend and långfredagen.
    assert previous_bank_day_iso("2026-04-07") == "2026-04-02"
    # Monday 28 December 2026: the weekend, annandag jul, juldagen and julafton.
    assert previous_bank_day_iso("2026-12-28") == "2026-12-23"
    # Across the year boundary: nyårsdagen is not a banking day, nyårsafton neither.
    assert previous_bank_day_iso("2027-01-04") == "2026-12-30"

  def test_refuses_a_date_it_cannot_read_instead_of_searching_forever(self) -> None:
    with pytest.raises(ValueError, match="Ogiltigt datum"):
      previous_bank_day_iso("24/4 2026")
