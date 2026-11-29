"""Port of src/lib/salary/__tests__/agi-reporting-period.test.ts (5 cases): the AGI redovisningsperiod follows the
payout month (kontantprincipen), not the earned month on the run."""

from api.salary.agi.reporting_period import (
  AgiReportingPeriod,
  agi_period_differs_from_run_period,
  agi_reporting_period,
  format_agi_period_compact,
  format_agi_period_dashed,
)


def _period(run: dict[str, object]) -> tuple[int, int]:
  p = agi_reporting_period(run)
  return p.period_year, p.period_month


class TestAgiReportingPeriod:
  def test_uses_the_payout_month_for_lon_i_efterskott(self) -> None:
    run = {"period_year": 2026, "period_month": 8, "payment_date": "2026-09-25"}
    assert _period(run) == (2026, 9)
    assert agi_period_differs_from_run_period(run) is True

  def test_crosses_the_year_boundary_with_the_payout_date(self) -> None:
    assert _period({"period_year": 2026, "period_month": 12, "payment_date": "2027-01-25"}) == (2027, 1)

  def test_equals_the_run_period_when_paid_inside_the_earned_month(self) -> None:
    run = {"period_year": 2026, "period_month": 3, "payment_date": "2026-03-25"}
    assert _period(run) == (2026, 3)
    assert agi_period_differs_from_run_period(run) is False

  def test_falls_back_to_the_run_period_when_payment_date_is_missing_or_malformed(self) -> None:
    assert _period({"period_year": 2026, "period_month": 6}) == (2026, 6)
    assert _period({"period_year": 2026, "period_month": 6, "payment_date": None}) == (2026, 6)
    assert _period({"period_year": 2026, "period_month": 6, "payment_date": "25/06/2026"}) == (2026, 6)
    assert _period({"period_year": 2026, "period_month": 6, "payment_date": "2026-13-01"}) == (2026, 6)

  def test_formats_the_compact_and_dashed_forms_with_a_zero_padded_month(self) -> None:
    period = AgiReportingPeriod(period_year=2026, period_month=9)
    assert format_agi_period_compact(period) == "202609"
    assert format_agi_period_dashed(period) == "2026-09"
