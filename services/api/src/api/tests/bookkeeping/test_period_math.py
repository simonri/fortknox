"""Ports of the pure period-math tests of the files bookkeeping.api.01 ported early:

- src/lib/bookkeeping/__tests__/validate-period-duration.test.ts (36)
- src/lib/bookkeeping/accruals/__tests__/compute.test.ts (20)
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import accruals_compute
from api.bookkeeping.accruals_compute import (
  InstallmentPlan,
  compute_installment_amounts,
  compute_installments,
  count_calendar_months,
  day_after,
  deferral_release_date,
  first_of_month,
  list_calendar_months,
  max_iso_date,
)
from api.bookkeeping.validate_period_duration import (
  check_period_duration,
  exceeds_fiscal_year_cap,
  is_first_fiscal_period,
  months_between,
  validate_period_duration,
)
from api.money import sum_ore
from api.tests.port_manifest import behind_pin

# ── validate-period-duration ─────────────────────────────────────────────────────────────────────────────────


class TestMonthsBetween:
  def test_returns_12_for_a_standard_calendar_year(self) -> None:
    assert months_between("2025-01-01", "2025-12-31") == 12

  def test_returns_18_for_an_18_month_period(self) -> None:
    assert months_between("2025-07-01", "2026-12-31") == 18

  def test_returns_1_for_a_single_month(self) -> None:
    assert months_between("2025-03-01", "2025-03-31") == 1

  def test_returns_3_for_a_quarter(self) -> None:
    assert months_between("2025-10-01", "2025-12-31") == 3


class TestValidatePeriodDuration:
  def test_returns_null_for_a_valid_12_month_period(self) -> None:
    assert validate_period_duration("2025-01-01", "2025-12-31") is None

  def test_returns_null_for_exactly_18_months(self) -> None:
    assert validate_period_duration("2025-07-01", "2026-12-31") is None

  def test_returns_null_for_a_short_first_year_1_month(self) -> None:
    assert validate_period_duration("2025-12-01", "2025-12-31") is None

  def test_returns_null_for_a_short_first_year_3_months(self) -> None:
    assert validate_period_duration("2025-10-01", "2025-12-31") is None

  def test_returns_error_for_19_months(self) -> None:
    result = validate_period_duration("2025-06-01", "2026-12-31")
    assert result is not None and "19 months" in result and "18 months" in result

  def test_returns_error_when_end_is_before_start(self) -> None:
    assert validate_period_duration("2025-06-01", "2025-01-31") == "Period end must be after period start"

  def test_returns_error_when_start_is_not_1st_of_month_by_default(self) -> None:
    result = validate_period_duration("2025-01-15", "2025-12-31") or ""
    assert "Period start must be the 1st of a month" in result
    assert "first fiscal year may start mid-month" in result
    assert "BFL 3 kap." in result

  def test_returns_error_when_start_is_not_1st_of_month_for_a_later_period(self) -> None:
    assert "Period start must be the 1st of a month" in (validate_period_duration("2025-03-25", "2025-12-31", is_first_period=False) or "")

  def test_allows_mid_month_start_for_first_fiscal_period(self) -> None:
    assert validate_period_duration("2025-03-25", "2025-12-31", is_first_period=True) is None

  def test_allows_mid_month_start_for_first_period_july(self) -> None:
    assert validate_period_duration("2025-07-15", "2025-12-31", is_first_period=True) is None

  def test_still_allows_day_1_start_for_first_period(self) -> None:
    assert validate_period_duration("2025-07-01", "2025-12-31", is_first_period=True) is None

  def test_enforces_end_of_month_even_for_first_period(self) -> None:
    assert validate_period_duration("2025-03-25", "2025-12-15", is_first_period=True) == "Period end must be the last day of a month"

  def test_enforces_18_month_max_for_first_period_with_mid_month_start(self) -> None:
    result = validate_period_duration("2025-01-15", "2026-12-31", is_first_period=True) or ""
    assert "months" in result and "18 months" in result

  def test_allows_a_short_first_period_3_months(self) -> None:
    assert validate_period_duration("2025-10-01", "2025-12-31", is_first_period=True) is None

  def test_allows_a_very_short_first_period_2_months_mid_month_start(self) -> None:
    assert validate_period_duration("2026-03-25", "2026-05-31", is_first_period=True) is None

  def test_allows_exactly_6_months_for_first_period(self) -> None:
    assert validate_period_duration("2026-07-01", "2026-12-31", is_first_period=True) is None

  def test_realistic_customer_case(self) -> None:
    assert validate_period_duration("2026-03-25", "2027-02-28", is_first_period=True) is None

  def test_returns_error_when_end_is_not_last_day_of_month(self) -> None:
    assert validate_period_duration("2025-01-01", "2025-12-15") == "Period end must be the last day of a month"

  def test_handles_february_end_non_leap_year(self) -> None:
    assert validate_period_duration("2025-01-01", "2025-02-28") is None

  def test_handles_february_end_leap_year(self) -> None:
    assert validate_period_duration("2024-01-01", "2024-02-29") is None

  def test_rejects_feb_28_in_a_leap_year(self) -> None:
    assert validate_period_duration("2024-01-01", "2024-02-28") == "Period end must be the last day of a month"

  def test_returns_null_for_a_broken_fiscal_year(self) -> None:
    assert validate_period_duration("2025-05-01", "2026-04-30") is None


# ── accruals/compute ─────────────────────────────────────────────────────────────────────────────────────────


class TestExceedsFiscalYearCap:
  @pytest.mark.parametrize(
    ("start", "end", "over"),
    [
      ("2024-03-01", "2025-08-31", False),  # exactly 18 months
      ("2024-03-15", "2025-08-31", False),  # a mid-month start counts its month, and fits
      ("2024-01-31", "2025-07-31", True),  # the day of the 31st, then 18 whole months
      ("2024-03-31", "2025-09-30", True),  # the same, ending in a shorter month
      ("2024-02-29", "2025-08-31", True),
      ("2024-03-01", "2025-09-30", True),  # 19 months
      ("2024-01-01", "2026-12-31", True),  # the 36 months on prod
    ],
  )
  def test_start_to_end(self, start: str, end: str, over: bool) -> None:
    assert exceeds_fiscal_year_cap(start, end) is over

  def test_is_the_cap_check_period_duration_refuses(self) -> None:
    issue = check_period_duration("2024-01-31", "2025-07-31", is_first_period=True)
    assert issue is not None
    assert (issue.rule, issue.months) == ("exceeds_18_months", 19)
    assert check_period_duration("2024-03-15", "2025-08-31", is_first_period=True) is None


class TestIsFirstFiscalPeriod:
  def test_is_the_year_no_recorded_year_starts_before(self) -> None:
    assert is_first_fiscal_period("2024-03-14", ["2025-01-01", "2026-01-01"]) is True
    assert is_first_fiscal_period("2025-01-01", ["2024-03-14", "2026-01-01"]) is False

  def test_is_not_the_year_behind_a_gap(self) -> None:
    assert is_first_fiscal_period("2025-01-01", ["2023-01-01"]) is False

  def test_takes_a_lone_year_as_the_first_and_may_be_handed_the_year_itself(self) -> None:
    assert is_first_fiscal_period("2025-01-01", []) is True
    assert is_first_fiscal_period("2025-01-01", ["2025-01-01"]) is True


def calendar_rule(start: str, end: str, *, is_first_period: bool = False) -> str | None:
  issue = check_period_duration(start, end, is_first_period=is_first_period, calendar_year_only=True)
  return issue.rule if issue else None


class TestCheckPeriodDurationOnAFormBoundToTheCalendarYear:
  def test_takes_a_calendar_year_and_a_first_year_from_any_day_to_31_december(self) -> None:
    assert calendar_rule("2026-01-01", "2026-12-31") is None
    assert calendar_rule("2026-03-10", "2026-12-31", is_first_period=True) is None
    assert calendar_rule("2025-07-14", "2026-12-31", is_first_period=True) is None

  def test_refuses_any_other_end_the_first_year_included(self) -> None:
    assert calendar_rule("2026-01-01", "2026-06-30") == "not_calendar_year_end"
    assert calendar_rule("2026-03-10", "2026-06-30", is_first_period=True) == "not_calendar_year_end"

  def test_refuses_a_later_year_starting_after_1_january(self) -> None:
    assert calendar_rule("2026-02-01", "2026-12-31") == "not_calendar_year_start"

  def test_still_holds_a_first_year_to_18_months(self) -> None:
    assert calendar_rule("2025-06-14", "2026-12-31", is_first_period=True) == "exceeds_18_months"

  def test_leaves_every_other_form_its_broken_year(self) -> None:
    assert check_period_duration("2025-09-01", "2026-08-31") is None


class TestFirstOfMonth:
  def test_truncates_to_the_first_of_the_month(self) -> None:
    assert first_of_month("2026-01-15") == "2026-01-01"
    assert first_of_month("2026-12-31") == "2026-12-01"
    assert first_of_month("2026-06-01") == "2026-06-01"


class TestCountCalendarMonths:
  def test_counts_months_touched_inclusive(self) -> None:
    assert count_calendar_months("2026-01-01", "2026-01-31") == 1
    assert count_calendar_months("2026-01-10", "2026-12-31") == 12
    assert count_calendar_months("2026-01-31", "2026-02-01") == 2

  def test_handles_year_boundaries_and_brutet_rakenskapsar(self) -> None:
    assert count_calendar_months("2026-11-15", "2027-02-14") == 4
    assert count_calendar_months("2026-07-01", "2027-06-30") == 12

  def test_throws_when_the_end_month_precedes_the_start_month(self) -> None:
    with pytest.raises(ValueError):
      count_calendar_months("2026-06-01", "2026-01-31")


class TestListCalendarMonths:
  def test_lists_first_of_month_dates_across_a_year_boundary(self) -> None:
    assert list_calendar_months("2026-11-15", "2027-02-14") == ["2026-11-01", "2026-12-01", "2027-01-01", "2027-02-01"]


class TestComputeInstallmentAmounts:
  def test_splits_evenly_when_the_amount_divides_cleanly(self) -> None:
    assert compute_installment_amounts(12000, 12) == [Decimal(1000)] * 12

  def test_distributes_remainder_ore_from_the_first_month_and_sums_exactly(self) -> None:
    amounts = compute_installment_amounts(10000, 12)
    assert amounts[:4] == [Decimal("833.34")] * 4
    assert amounts[4:] == [Decimal("833.33")] * 8
    assert sum(amounts) == 10000

  def test_sums_exactly_for_awkward_totals(self) -> None:
    for total, months in [(0.13, 12), (1, 3), (99.99, 7), (12345.67, 11), (50000, 36), (3333.33, 2)]:
      amounts = compute_installment_amounts(total, months)
      assert len(amounts) == months
      assert all(a > 0 for a in amounts)
      assert sum_ore(amounts) == Decimal(str(total))
      assert (max(amounts) - min(amounts)) * 100 <= 1

  def test_rejects_totals_too_small_to_give_every_month_an_ore(self) -> None:
    with pytest.raises(ValueError, match="(?i)too small"):
      compute_installment_amounts(0.05, 12)


class TestComputeInstallments:
  def test_pairs_months_with_amounts(self) -> None:
    plan = compute_installments(12000, "2026-01-15", "2026-12-31")
    assert len(plan) == 12
    assert plan[0] == InstallmentPlan(period_month="2026-01-01", amount=Decimal(1000))
    assert plan[11] == InstallmentPlan(period_month="2026-12-01", amount=Decimal(1000))


class TestMaxIsoDateAndDayAfter:
  def test_returns_the_latest_date_and_ignores_null(self) -> None:
    assert max_iso_date("2026-01-01", "2026-03-15", None, None) == "2026-03-15"
    assert max_iso_date("2026-01-01") == "2026-01-01"
    with pytest.raises(ValueError):
      max_iso_date(None, None)

  def test_computes_the_day_after_across_month_and_year_boundaries(self) -> None:
    assert day_after("2026-03-31") == "2026-04-01"
    assert day_after("2026-12-31") == "2027-01-01"
    assert day_after("2026-02-28") == "2026-03-01"
    assert day_after("2028-02-28") == "2028-02-29"
    assert day_after("2026-06-14") == "2026-06-15"


class TestDeferralReleaseDate:
  def test_keeps_the_first_of_the_month_when_the_schedule_names_no_day(self) -> None:
    assert deferral_release_date("2026-09-01", None) == "2026-09-01"

  def test_books_on_the_named_day_of_the_month(self) -> None:
    assert deferral_release_date("2026-09-01", 14) == "2026-09-14"
    assert deferral_release_date("2026-12-01", 1) == "2026-12-01"

  def test_clamps_a_day_the_month_does_not_have_to_its_last_day(self) -> None:
    assert deferral_release_date("2026-02-01", 30) == "2026-02-28"
    assert deferral_release_date("2028-02-01", 31) == "2028-02-29"
    assert deferral_release_date("2026-04-01", 31) == "2026-04-30"
    assert deferral_release_date("2026-01-01", 31) == "2026-01-31"

  def test_raises_on_a_day_outside_1_to_31(self) -> None:
    for day in (0, 32, 1.5):
      with pytest.raises(ValueError, match="Invalid release day"):
        deferral_release_date("2026-01-01", day)  # type: ignore[arg-type]


def replan(total_amount: int, period_end: str, posted: list[tuple[str, Any]]) -> list[tuple[str, Decimal]]:
  """replanPendingInstallments from 2026-01-01, looked up by name until bookkeeping.delta.17 ports it."""
  plan = getattr(accruals_compute, "replan_pending_installments")(  # noqa: B009
    total_amount=total_amount,
    period_start="2026-01-01",
    period_end=period_end,
    posted=[{"period_month": month, "amount": amount} for month, amount in posted],
  )
  return [(p.period_month, p.amount) for p in plan]


@behind_pin("files", "src/lib/bookkeeping/accruals/compute.ts", "replanPendingInstallments")
class TestReplanPendingInstallments:
  POSTED = (("2026-01-01", 1000), ("2026-02-01", 1000))

  def test_splits_the_remainder_equally_over_the_months_of_the_new_period_that_have_no_posted_month(self) -> None:
    # 12 000 over Jan-Dec, Jan and Feb posted: 10 000 left, now over Mar-Jun.
    plan = replan(12000, "2026-06-30", [*self.POSTED])
    assert plan == [(month, Decimal(2500)) for month in ("2026-03-01", "2026-04-01", "2026-05-01", "2026-06-01")]

  def test_extends_the_period_and_posted_plus_planned_add_up_to_the_total_to_the_ore(self) -> None:
    plan = replan(1000, "2027-01-31", [("2026-01-01", Decimal("83.34"))])
    assert len(plan) == 12
    assert (plan[0][0], plan[11][0]) == ("2026-02-01", "2027-01-01")
    amounts = [amount for _, amount in plan]
    assert sum_ore([Decimal("83.34"), *amounts]) == 1000
    assert (max(amounts) - min(amounts)) * 100 <= 1

  def test_plans_around_a_posted_month_that_is_not_the_first(self) -> None:
    """A stuck earlier month."""
    assert replan(3000, "2026-03-31", [("2026-02-01", 1000)]) == [("2026-01-01", Decimal(1000)), ("2026-03-01", Decimal(1000))]

  def test_raises_when_a_posted_month_lies_after_the_new_end_or_no_month_is_left(self) -> None:
    with pytest.raises(ValueError, match="after the new period end"):
      replan(12000, "2026-01-31", [*self.POSTED])
    with pytest.raises(ValueError, match="No month is left"):
      replan(12000, "2026-02-28", [*self.POSTED])
