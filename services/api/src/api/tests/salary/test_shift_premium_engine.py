"""Port of src/lib/salary/__tests__/shift-premium-engine.test.ts (17 cases): OB and övertid lines from worked days and
the company's shift premium rules. Every worked day asks tax's holiday calendar (stub
api.tax.service.is_swedish_holiday_iso), faked with the TS's own getSwedishHolidays while the stub stands."""

from typing import Any

import pytest
from api.money import js_round2
from api.salary.shift_premium_engine import compute_premium_lines
from api.tax import service as tax
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.owner_fakes import is_swedish_holiday_iso


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax, "is_swedish_holiday_iso", is_swedish_holiday_iso)


def base_rule(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "rule-1",
    "company_id": "co-1",
    "name": "",
    "applies_to_all_employees": True,
    "applies_to_employee_ids": [],
    "day_of_week": [1, 2, 3, 4, 5, 6, 7],
    "start_time": "00:00",
    "end_time": "00:00",
    "amount_form": "percent_of_hourly",
    "premium_percent": 25,
    "monthly_divisor": None,
    "sek_per_hour": None,
    "hourly_divisor": None,
    "valid_from": None,
    "valid_to": None,
    "item_type": "ob_weekday_evening",
    "priority": 0,
    "is_active": True,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
    "created_by": None,
    **overrides,
  }


def r2(n: float) -> float:
  return float(js_round2(n))


def premium(employee_id: str = "emp-1", *, base_hourly_rate: float, worked_days: list[dict[str, Any]], rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return compute_premium_lines(employee_id=employee_id, base_hourly_rate=base_hourly_rate, worked_days=worked_days, rules=rules)


class TestBasicSemantics:
  def test_returns_no_lines_when_there_are_no_rules(self) -> None:
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-25", "hours": 8, "start_time": "09:00", "end_time": "17:00"}], rules=[])
    assert result == []

  def test_returns_no_lines_when_there_are_no_worked_days(self) -> None:
    assert premium(base_hourly_rate=200, worked_days=[], rules=[base_rule()]) == []

  def test_standard_weekday_09_17_with_no_matching_rule_yields_no_premium(self) -> None:
    evening = base_rule(id="r-evening", day_of_week=[1, 2, 3, 4, 5], start_time="18:00", end_time="22:00", premium_percent=25, item_type="ob_weekday_evening")
    # 2026-05-25 is a Monday
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-25", "hours": 8, "start_time": "09:00", "end_time": "17:00"}], rules=[evening])
    assert result == []


class TestWeekendRule:
  def test_saturday_06_22_with_33_percent_rule_generates_8h_premium(self) -> None:
    weekend = base_rule(id="r-weekend", name="Lördag", day_of_week=[6], start_time="06:00", end_time="22:00", premium_percent=33, item_type="ob_weekend")
    # 2026-05-23 = Saturday
    result = premium(base_hourly_rate=250, worked_days=[{"work_date": "2026-05-23", "hours": 8, "start_time": "08:00", "end_time": "16:00"}], rules=[weekend])
    assert len(result) == 1
    assert result[0]["itemType"] == "ob_weekend"
    assert result[0]["hours"] == 8
    # 250 x 8 x 0.33 = 660
    assert result[0]["amount"] == r2(250 * 8 * 0.33)
    assert result[0]["sourceRuleId"] == "r-weekend"

  def test_sunday_full_day_with_100_percent_rule_pays_full_premium(self) -> None:
    # full-day special case (00:00 to 00:00 = 24h)
    sunday = base_rule(id="r-sunday", day_of_week=[7], start_time="00:00", end_time="00:00", premium_percent=100, item_type="ob_holiday")
    # 2026-05-24 = Sunday
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-24", "hours": 8, "start_time": "09:00", "end_time": "17:00"}], rules=[sunday])
    assert len(result) == 1
    assert result[0]["itemType"] == "ob_holiday"
    assert result[0]["hours"] == 8
    assert result[0]["amount"] == r2(200 * 8 * 1.0)


class TestHolidayGating:
  def test_ob_holiday_fires_on_midsommarafton_2025_but_not_on_a_regular_sunday(self) -> None:
    # all days: gating is by holiday calendar, not weekday; full 24h window
    holiday = base_rule(
      id="r-holiday", name="OB helgdag", day_of_week=[1, 2, 3, 4, 5, 6, 7], start_time="00:00", end_time="00:00", premium_percent=100, item_type="ob_holiday"
    )

    # Midsommarafton 2025 is Friday 20 June: a Swedish public holiday despite being a weekday.
    midsommarafton = premium(
      base_hourly_rate=250, worked_days=[{"work_date": "2025-06-20", "hours": 8, "start_time": "08:00", "end_time": "16:00"}], rules=[holiday]
    )
    assert len(midsommarafton) == 1
    assert midsommarafton[0]["itemType"] == "ob_holiday"
    assert midsommarafton[0]["hours"] == 8
    assert midsommarafton[0]["amount"] == r2(250 * 8 * 1.0)

    # A regular Sunday (2026-05-31, after Pingstdagen on the 24th): day_of_week alone is not enough for ob_holiday.
    regular_sunday = premium(
      base_hourly_rate=250, worked_days=[{"work_date": "2026-05-31", "hours": 8, "start_time": "08:00", "end_time": "16:00"}], rules=[holiday]
    )
    assert regular_sunday == []


class TestNightShiftCrossingMidnight:
  def test_22_06_night_rule_covers_both_halves_correctly(self) -> None:
    night = base_rule(id="r-night", day_of_week=[1, 2, 3, 4, 5, 6, 7], start_time="22:00", end_time="06:00", premium_percent=50, item_type="ob_night")
    # Shift 22:00-06:00 on Monday wraps into Tuesday
    result = premium(base_hourly_rate=300, worked_days=[{"work_date": "2026-05-25", "hours": 8, "start_time": "22:00", "end_time": "06:00"}], rules=[night])
    assert len(result) == 1
    assert result[0]["hours"] == 8
    # 300 x 8 x 0.5 = 1200
    assert result[0]["amount"] == r2(300 * 8 * 0.5)

  def test_shift_18_04_with_night_rule_22_06_only_awards_6h(self) -> None:
    night = base_rule(id="r-night", day_of_week=[1, 2, 3, 4, 5, 6, 7], start_time="22:00", end_time="06:00", premium_percent=50, item_type="ob_night")
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-25", "hours": 10, "start_time": "18:00", "end_time": "04:00"}], rules=[night])
    assert len(result) == 1
    # 22:00-24:00 = 2h, 00:00-04:00 = 4h, total 6h
    assert result[0]["hours"] == 6
    assert result[0]["amount"] == r2(200 * 6 * 0.5)


class TestPartialOverlap:
  def test_weekday_rule_18_22_with_shift_16_22_generates_4h_premium(self) -> None:
    eve = base_rule(id="r-eve", day_of_week=[1, 2, 3, 4, 5], start_time="18:00", end_time="22:00", premium_percent=25, item_type="ob_weekday_evening")
    # 2026-05-25 = Monday
    result = premium(base_hourly_rate=250, worked_days=[{"work_date": "2026-05-25", "hours": 6, "start_time": "16:00", "end_time": "22:00"}], rules=[eve])
    assert len(result) == 1
    assert result[0]["hours"] == 4
    assert result[0]["amount"] == r2(250 * 4 * 0.25)


class TestOverlappingRules:
  def test_priority_wins_when_two_rules_cover_the_same_interval(self) -> None:
    low = base_rule(id="r-low", day_of_week=[6], start_time="08:00", end_time="18:00", premium_percent=33, item_type="ob_weekend", priority=0)
    high = base_rule(id="r-high", day_of_week=[6], start_time="10:00", end_time="14:00", premium_percent=100, item_type="ob_holiday", priority=10)
    # 2026-10-31 = Saturday AND Alla helgons dag: both ob_weekend and ob_holiday rules are eligible.
    result = premium(
      base_hourly_rate=200, worked_days=[{"work_date": "2026-10-31", "hours": 10, "start_time": "08:00", "end_time": "18:00"}], rules=[low, high]
    )
    # 6h low (08-10 + 14-18) + 4h high (10-14).
    assert len(result) == 2
    low_line = next((r for r in result if r["sourceRuleId"] == "r-low"), None)
    high_line = next((r for r in result if r["sourceRuleId"] == "r-high"), None)
    assert low_line is not None and low_line["hours"] == 6
    assert high_line is not None and high_line["hours"] == 4
    # Total premium hours = 6 + 4 = 10 (no double count)
    assert low_line["hours"] + high_line["hours"] == 10

  def test_ties_broken_by_higher_premium_percent_when_priority_equal(self) -> None:
    a = base_rule(id="r-a", day_of_week=[6], start_time="08:00", end_time="18:00", premium_percent=33, item_type="ob_weekend", priority=0)
    b = base_rule(id="r-b", day_of_week=[6], start_time="08:00", end_time="18:00", premium_percent=50, item_type="ob_weekend", priority=0)
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-23", "hours": 10, "start_time": "08:00", "end_time": "18:00"}], rules=[a, b])
    assert len(result) == 1
    assert result[0]["sourceRuleId"] == "r-b"
    assert result[0]["hours"] == 10


class TestHoursOnlyFallback:
  def test_hours_only_worked_day_uses_default_08_17(self) -> None:
    eve = base_rule(id="r-eve", day_of_week=[1, 2, 3, 4, 5], start_time="18:00", end_time="22:00", premium_percent=25, item_type="ob_weekday_evening")
    midday = base_rule(id="r-day", day_of_week=[1, 2, 3, 4, 5], start_time="10:00", end_time="14:00", premium_percent=10, item_type="ob_weekday_evening")
    # no times: default 08-17
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-25", "hours": 8}], rules=[eve, midday])
    # Evening rule must NOT match (18-22 outside 08-17). Mid-day rule matches 10-14.
    assert len(result) == 1
    assert result[0]["sourceRuleId"] == "r-day"
    assert result[0]["hours"] == 4


class TestEmployeeFiltering:
  def test_employee_specific_rule_does_not_apply_to_other_employees(self) -> None:
    rule = base_rule(
      id="r-specific",
      applies_to_all_employees=False,
      applies_to_employee_ids=["emp-2"],
      day_of_week=[6],
      start_time="06:00",
      end_time="22:00",
      premium_percent=33,
      item_type="ob_weekend",
    )
    day = {"work_date": "2026-05-23", "hours": 8, "start_time": "09:00", "end_time": "17:00"}
    assert premium("emp-1", base_hourly_rate=200, worked_days=[day], rules=[rule]) == []

    right = premium("emp-2", base_hourly_rate=200, worked_days=[day], rules=[rule])
    assert len(right) == 1
    assert right[0]["hours"] == 8

  def test_inactive_rules_are_ignored(self) -> None:
    rule = base_rule(id="r-inactive", day_of_week=[6], start_time="06:00", end_time="22:00", premium_percent=33, item_type="ob_weekend", is_active=False)
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-23", "hours": 8, "start_time": "09:00", "end_time": "17:00"}], rules=[rule])
    assert result == []


class TestMultipleWorkedDays:
  def test_emits_one_line_per_work_date_and_winning_rule(self) -> None:
    weekend = base_rule(id="r-weekend", day_of_week=[6, 7], start_time="00:00", end_time="00:00", premium_percent=50, item_type="ob_weekend")
    result = premium(
      base_hourly_rate=200,
      worked_days=[
        {"work_date": "2026-05-23", "hours": 8, "start_time": "08:00", "end_time": "16:00"},
        {"work_date": "2026-05-24", "hours": 8, "start_time": "08:00", "end_time": "16:00"},
      ],
      rules=[weekend],
    )
    assert len(result) == 2
    assert result[0]["workDate"] == "2026-05-23"
    assert result[1]["workDate"] == "2026-05-24"
    assert all(r["hours"] == 8 for r in result)


class TestInvalidInputs:
  def test_zero_hourly_rate_yields_no_premium(self) -> None:
    rule = base_rule(day_of_week=[6], start_time="06:00", end_time="22:00", item_type="ob_weekend")
    result = premium(base_hourly_rate=0, worked_days=[{"work_date": "2026-05-23", "hours": 8, "start_time": "08:00", "end_time": "16:00"}], rules=[rule])
    assert result == []

  def test_worked_day_with_zero_hours_is_ignored(self) -> None:
    rule = base_rule(day_of_week=[6], start_time="06:00", end_time="22:00", item_type="ob_weekend")
    result = premium(base_hourly_rate=200, worked_days=[{"work_date": "2026-05-23", "hours": 0, "start_time": "08:00", "end_time": "16:00"}], rules=[rule])
    assert result == []
