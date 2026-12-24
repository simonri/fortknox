"""Port of src/lib/salary/__tests__/next-run-period.test.ts (26 cases): the pay month a run gets when the caller
names none, and the payment date it defaults to. The 9 runPeriodChoices cases are the web copy's
(apps/web/src/lib/salary/next-run-period.test.ts)."""

from datetime import UTC, datetime

import pytest
from api.salary.next_run_period import default_run_payment_date, format_run_period, next_run_period

MID_SEPTEMBER = datetime(2026, 9, 21, 17, 5)


class TestNextRunPeriod:
  def test_is_the_month_now_falls_in_when_the_company_has_no_runs(self) -> None:
    assert next_run_period([], MID_SEPTEMBER) == {"period_year": 2026, "period_month": 9}

  def test_is_the_month_after_the_latest_run_whatever_now_is(self) -> None:
    assert next_run_period([{"period_year": 2026, "period_month": 6, "status": "booked"}], MID_SEPTEMBER) == {"period_year": 2026, "period_month": 7}

  def test_counts_a_run_that_is_still_a_draft(self) -> None:
    runs = [{"period_year": 2026, "period_month": 9, "status": "draft"}, {"period_year": 2026, "period_month": 8, "status": "booked"}]
    assert next_run_period(runs, MID_SEPTEMBER) == {"period_year": 2026, "period_month": 10}

  def test_rolls_december_into_january_of_the_next_year(self) -> None:
    assert next_run_period([{"period_year": 2026, "period_month": 12, "status": "paid"}], MID_SEPTEMBER) == {"period_year": 2027, "period_month": 1}

  def test_does_not_depend_on_the_order_of_the_rows(self) -> None:
    runs = [
      {"period_year": 2025, "period_month": 12, "status": "booked"},
      {"period_year": 2026, "period_month": 2, "status": "booked"},
      {"period_year": 2026, "period_month": 1, "status": "booked"},
    ]
    assert next_run_period(runs, MID_SEPTEMBER) == {"period_year": 2026, "period_month": 3}

  def test_compares_the_year_before_the_month(self) -> None:
    runs = [{"period_year": 2025, "period_month": 11, "status": "booked"}, {"period_year": 2026, "period_month": 2, "status": "booked"}]
    assert next_run_period(runs, MID_SEPTEMBER) == {"period_year": 2026, "period_month": 3}

  def test_skips_a_corrected_run(self) -> None:
    runs = [{"period_year": 2026, "period_month": 9, "status": "corrected"}, {"period_year": 2026, "period_month": 8, "status": "booked"}]
    assert next_run_period(runs, MID_SEPTEMBER) == {"period_year": 2026, "period_month": 9}

  def test_falls_back_to_now_when_every_run_is_corrected(self) -> None:
    assert next_run_period([{"period_year": 2026, "period_month": 5, "status": "corrected"}], MID_SEPTEMBER) == {"period_year": 2026, "period_month": 9}

  def test_treats_a_row_without_a_status_as_live(self) -> None:
    assert next_run_period([{"period_year": 2026, "period_month": 6}], MID_SEPTEMBER) == {"period_year": 2026, "period_month": 7}

  def test_reads_untyped_string_values_the_way_number_does(self) -> None:
    assert next_run_period([{"period_year": "2026", "period_month": "12"}], MID_SEPTEMBER) == {"period_year": 2027, "period_month": 1}

  def test_ignores_a_row_whose_period_is_not_a_real_month(self) -> None:
    runs = [{"period_year": 2026, "period_month": 13}, {"period_year": "x", "period_month": 4}, {"period_year": 2026, "period_month": 3}]
    assert next_run_period(runs, MID_SEPTEMBER) == {"period_year": 2026, "period_month": 4}

  def test_reads_the_swedish_month_of_now_at_a_year_boundary(self) -> None:
    assert next_run_period([], datetime(2026, 12, 31, 22, 30, tzinfo=UTC)) == {"period_year": 2026, "period_month": 12}
    assert next_run_period([], datetime(2026, 12, 31, 23, 30, tzinfo=UTC)) == {"period_year": 2027, "period_month": 1}


class TestFormatRunPeriod:
  def test_is_yyyy_mm_with_a_padded_month(self) -> None:
    assert format_run_period({"period_year": 2026, "period_month": 9}) == "2026-09"
    assert format_run_period({"period_year": 2026, "period_month": 12}) == "2026-12"


class TestDefaultRunPaymentDate:
  @pytest.mark.parametrize(
    ("year", "month", "pay_day", "expected"),
    [
      pytest.param(2026, 11, 25, "2026-11-25", id="the company pay day in the run month"),
      pytest.param(2026, 11, 5, "2026-11-05", id="pads a single-digit pay day"),
      pytest.param(2026, 11, None, "2026-11-25", id="the 25th without a settings row"),
      pytest.param(2027, 2, 28, "2027-02-28", id="stays inside a short month"),
    ],
  )
  def test_payment_date(self, year: int, month: int, pay_day: int | None, expected: str) -> None:
    assert default_run_payment_date({"period_year": year, "period_month": month}, pay_day) == expected
