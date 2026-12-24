"""src/lib/vat/__tests__/period-defaults.test.ts and period-stepping.test.ts. The TS cases build local-time dates; here a
date is midnight UTC, which is the same Swedish calendar day."""

from datetime import datetime
from typing import Any

from api.vat.period_defaults import (
  VatPeriodType,
  compare_vat_periods,
  current_vat_period,
  last_ended_calendar_period,
  most_recent_ended_vat_period,
  next_vat_period,
)


def ended(period_type: VatPeriodType, year: int, month: int, day: int, **options: Any) -> tuple[int, int]:
  period = most_recent_ended_vat_period(period_type, datetime(year, month, day), **options)
  return period["year"], period["period"]


class TestMostRecentEndedVatPeriodMonthly:
  """Standard filers: month M is due the 12th/17th of M+2."""

  def test_returns_m_minus_2_while_the_deadline_for_it_is_still_open(self) -> None:
    # June's declaration is due 17 Aug (August deadline day).
    assert ended("monthly", 2026, 8, 6) == (2026, 6)

  def test_advances_to_m_minus_1_once_the_deadline_has_passed(self) -> None:
    # June is filed; July (due 12 Sep) is the open one.
    assert ended("monthly", 2026, 8, 20) == (2026, 7)

  def test_uses_the_12th_as_deadline_day_outside_january_and_august(self) -> None:
    assert ended("monthly", 2026, 3, 12) == (2026, 1)
    assert ended("monthly", 2026, 3, 13) == (2026, 2)

  def test_rolls_back_across_the_year_boundary_in_january(self) -> None:
    # November 2025 is due 17 Jan (January deadline day).
    assert ended("monthly", 2026, 1, 10) == (2025, 11)
    # After the January deadline: December 2025 is the open one.
    assert ended("monthly", 2026, 1, 20) == (2025, 12)

  def test_keeps_the_m_minus_2_period_through_an_adjusted_banking_day_deadline(self) -> None:
    # 17 January 2026 is Saturday, so the deadline moves to Monday 19th.
    assert ended("monthly", 2026, 1, 19) == (2025, 11)
    assert ended("monthly", 2026, 1, 20) == (2025, 12)

  def test_over_40m_filers_always_get_m_minus_1(self) -> None:
    # Month M is due the 26th of M+1.
    assert ended("monthly", 2026, 8, 6, over_40m=True) == (2026, 7)
    assert ended("monthly", 2026, 1, 10, over_40m=True) == (2025, 12)


class TestMostRecentEndedVatPeriodQuarterly:
  def test_returns_the_previous_quarter_mid_year(self) -> None:
    assert ended("quarterly", 2026, 8, 6) == (2026, 2)

  def test_rolls_back_to_q4_of_the_previous_year_during_q1(self) -> None:
    assert ended("quarterly", 2026, 2, 28) == (2025, 4)

  def test_returns_q1_at_the_start_of_q2(self) -> None:
    assert ended("quarterly", 2026, 4, 1) == (2026, 1)

  def test_returns_q3_in_december(self) -> None:
    assert ended("quarterly", 2026, 12, 31) == (2026, 3)


class TestLastEndedCalendarPeriod:
  """The periodisk sammanställning is due the 25th of the month after its period (SFL 35 kap 9 §), so its view opens on the
  period that just ended."""

  def test_returns_the_previous_quarter_not_the_running_one(self) -> None:
    assert last_ended_calendar_period("quarterly", datetime(2026, 11, 22)) == {"year": 2026, "period": 3}
    assert last_ended_calendar_period("quarterly", datetime(2026, 4, 1)) == {"year": 2026, "period": 1}

  def test_returns_q4_of_last_year_in_the_first_quarter(self) -> None:
    assert last_ended_calendar_period("quarterly", datetime(2027, 1, 1)) == {"year": 2026, "period": 4}
    assert last_ended_calendar_period("quarterly", datetime(2027, 3, 31)) == {"year": 2026, "period": 4}

  def test_returns_the_previous_month_december_of_last_year_in_january(self) -> None:
    assert last_ended_calendar_period("monthly", datetime(2026, 11, 22)) == {"year": 2026, "period": 10}
    assert last_ended_calendar_period("monthly", datetime(2027, 1, 10)) == {"year": 2026, "period": 12}
    assert last_ended_calendar_period("monthly", datetime(2027, 2, 10)) == {"year": 2027, "period": 1}


class TestCurrentVatPeriod:
  today = datetime(2026, 9, 17)

  def test_returns_the_running_quarter_and_month(self) -> None:
    assert current_vat_period("quarterly", self.today) == {"year": 2026, "period": 3}
    assert current_vat_period("monthly", self.today) == {"year": 2026, "period": 9}

  def test_returns_the_running_rakenskapsar_keyed_by_the_year_it_ends(self) -> None:
    assert current_vat_period("yearly", self.today) == {"year": 2026, "period": 1}
    assert current_vat_period("yearly", self.today, fiscal_year_end_month=6) == {"year": 2027, "period": 1}
    assert current_vat_period("yearly", self.today, fiscal_year_end_month=9) == {"year": 2026, "period": 1}


class TestNextVatPeriod:
  def test_steps_within_the_year(self) -> None:
    assert next_vat_period("quarterly", {"year": 2026, "period": 2}) == {"year": 2026, "period": 3}
    assert next_vat_period("monthly", {"year": 2026, "period": 6}) == {"year": 2026, "period": 7}

  def test_rolls_over_the_year_boundary(self) -> None:
    assert next_vat_period("quarterly", {"year": 2025, "period": 4}) == {"year": 2026, "period": 1}
    assert next_vat_period("monthly", {"year": 2025, "period": 12}) == {"year": 2026, "period": 1}
    assert next_vat_period("yearly", {"year": 2025, "period": 1}) == {"year": 2026, "period": 1}


class TestCompareVatPeriods:
  def test_orders_by_year_then_period(self) -> None:
    assert compare_vat_periods({"year": 2025, "period": 4}, {"year": 2026, "period": 1}) < 0
    assert compare_vat_periods({"year": 2026, "period": 2}, {"year": 2026, "period": 2}) == 0
    assert compare_vat_periods({"year": 2026, "period": 3}, {"year": 2026, "period": 2}) > 0
