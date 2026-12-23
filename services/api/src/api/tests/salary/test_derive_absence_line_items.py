"""Port of src/lib/salary/__tests__/derive-absence-line-items.test.ts (46 cases): payroll line items derived from the
per-day absence records. The whole input space is also pinned by the parity fixtures derive_absence and
sjukloneperioder (tests/parity/salary)."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from api.money import js_math_round
from api.salary.calculation_policy import DEFAULT_SALARY_CALCULATION_POLICY, parse_policy
from api.salary.derive_absence_line_items import build_sjukloneperioder, derive_absence_line_items, sjukloneperiod_gap_tolerance
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.owner_fakes import is_swedish_holiday_iso


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  """tax's holiday calendar (stub) says whether a gap between two sick rows held a working day."""
  fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)


CONFIG: dict[str, Any] = {
  "configYear": 2026,
  "avgifterTotal": 0.3142,
  "avgifterAlderspension": 0.1021,
  "avgifterSjukforsakring": 0.0355,
  "avgifterForaldraforsakring": 0.02,
  "avgifterEfterlevandepension": 0.003,
  "avgifterArbetsmarknad": 0.0264,
  "avgifterArbetsskada": 0.001,
  "avgifterAllmanLoneavgift": 0.1262,
  "avgifterReduced65plus": 0.1021,
  "avgifterYouthRate": 0.2081,
  "avgifterYouthSalaryCap": 25000,
  "avgifterVaxaStodRate": 0.1021,
  "avgifterVaxaStodCap": 35000,
  "avgifterMinimumAnnual": 1000,
  "egenavgifterTotal": 0.2897,
  "slpRate": 0.2426,
  "prisbasbelopp": 59200,
  "inkomstbasbelopp": 83400,
  "maxPgi": 625500,
  "sgiCeiling": 592000,
  "statligSkattBrytpunkt": 660400,
  "traktamenteHeldag": 300,
  "traktamenteHalvdag": 150,
  "traktamenteNatt": 150,
  "milersattningEgenBil": 25,
  "milersattningFormansbilFossil": 12,
  "milersattningFormansbilEl": 9.5,
  "kostformanHeldag": 310,
  "kostformanLunch": 124,
  "kostformanFrukost": 62,
  "friskvardCap": 5000,
  "bilformanSlr": 0.0255,
  "sjuklonRate": 0.8,
  "karensavdragFactor": 0.2,
  "maxKarensavdragPerYear": 10,
  "reducedAvgiftAge": 67,
}


def days(entries: list[tuple[str, str]]) -> list[dict[str, Any]]:
  return [{"absence_date": d, "absence_type": t, "hours": 8} for d, t in entries]


def derive(**over: Any) -> dict[str, Any]:
  """deriveAbsenceLineItems(baseInput(over))."""
  base: dict[str, Any] = {
    "monthly_salary": 30000,
    "payroll_config": CONFIG,
    "period_days": [],
    "lookback_sick_dates": [],
    "vab_days_ytd": 0,
    "parental_days_pregnancy_ytd": 0,
  }
  return derive_absence_line_items(**{**base, **over})


def find(result: dict[str, Any], item_type: str) -> dict[str, Any] | None:
  return next((li for li in result["lineItems"] if li["item_type"] == item_type), None)


def of_type(result: dict[str, Any], item_type: str) -> list[dict[str, Any]]:
  return [li for li in result["lineItems"] if li["item_type"] == item_type]


def r2(x: float) -> float:
  return js_math_round(x * 100) / 100


def _iso(d: date) -> str:
  return d.isoformat()


class TestBuildSjukloneperioder:
  def test_treats_consecutive_days_as_one_period(self) -> None:
    segs = build_sjukloneperioder(["2026-04-06", "2026-04-07", "2026-04-08"])
    assert len(segs) == 1
    assert segs[0]["sickDayCount"] == 3
    assert segs[0]["startDate"] == "2026-04-06"
    assert segs[0]["endDate"] == "2026-04-08"

  def test_merges_segments_within_5_day_aterinsjuknande_window(self) -> None:
    # Gap from last sick (Wed Apr 8) to next (Tue Apr 14) = 6 calendar days: a new period.
    assert len(build_sjukloneperioder(["2026-04-06", "2026-04-07", "2026-04-08", "2026-04-14"])) == 2
    # Wed Apr 8 to Mon Apr 13 = 5 days: the same period.
    segs2 = build_sjukloneperioder(["2026-04-06", "2026-04-07", "2026-04-08", "2026-04-13"])
    assert len(segs2) == 1
    assert segs2[0]["sickDayCount"] == 4

  def test_starts_a_new_period_when_gap_is_over_5_days(self) -> None:
    assert len(build_sjukloneperioder(["2026-04-06", "2026-04-13"])) == 2

  def test_widens_the_gap_to_the_schedule_for_sparse_schedules(self) -> None:
    # #2876. One working day a week: consecutive scheduled days are 7 apart.
    assert sjukloneperiod_gap_tolerance(1) == 7
    assert sjukloneperiod_gap_tolerance(2) == 6
    # Three or more days a week never need more than the law's 5.
    for n in (3, 4, 5, 7):
      assert sjukloneperiod_gap_tolerance(n) == 5
    # Missing or nonsense schedule = the five-day week.
    for n in (None, 0, -1, float("nan")):
      assert sjukloneperiod_gap_tolerance(n) == 5

    # Sick on five consecutive Wednesdays, one day a week: one period.
    weekly = ["2026-09-02", "2026-09-09", "2026-09-16", "2026-09-23", "2026-09-30"]
    assert len(build_sjukloneperioder(weekly, 1)) == 1
    assert build_sjukloneperioder(weekly, 1)[0]["sickDayCount"] == 5
    # The same dates on a five-day week are five separate periods (unchanged).
    assert len(build_sjukloneperioder(weekly, 5)) == 5
    assert len(build_sjukloneperioder(weekly)) == 5
    # A 14-day gap on a one-day week means she worked in between: new period.
    assert len(build_sjukloneperioder(["2026-09-02", "2026-09-16"], 1)) == 2
    # Two days a week (Tuesday and Wednesday): Wednesday to Tuesday is 6.
    assert len(build_sjukloneperioder(["2026-09-02", "2026-09-08", "2026-09-09"], 2)) == 1
    assert len(build_sjukloneperioder(["2026-09-02", "2026-09-09"], 2)) == 2

  def test_returns_empty_for_empty_input(self) -> None:
    assert build_sjukloneperioder([]) == []

  def test_deduplicates_duplicate_dates(self) -> None:
    segs = build_sjukloneperioder(["2026-04-06", "2026-04-06", "2026-04-07"])
    assert len(segs) == 1
    assert segs[0]["sickDayCount"] == 2


def _prior_month_firsts(n: int) -> list[str]:
  """Single-day periods on the 1st of each month before April 2026 (months 3, 2, 1, 12, ...)."""
  out: list[str] = []
  for i in range(n):
    month = ((4 - 1 + 12 - i - 1) % 12) + 1
    year = 2026 if i < 3 else 2025
    out.append(f"{year}-{month:02d}-01")
  return out


class TestSick:
  def test_emits_karensavdrag_for_a_single_sick_day(self) -> None:
    result = derive(period_days=days([("2026-04-06", "sick")]))
    karens = find(result, "sick_karens")
    assert karens is not None
    assert karens["quantity"] == 1
    assert karens["amount"] < 0
    # Day one also receives sjuklön (SjLL 6 § since 2019): the 20 % gap on that day is deducted next to the karens.
    day_one = find(result, "sick_day2_14")
    assert day_one is not None
    assert day_one["quantity"] == 1
    assert day_one["amount"] == -285.71  # 1428.57 lost, 1142.86 sjuklön
    assert result["aggregated"]["sickDays"] == 1

  def test_emits_karens_and_day_2_14_for_a_5_day_period(self) -> None:
    result = derive(period_days=days([(f"2026-04-{d:02d}", "sick") for d in range(6, 11)]))
    assert find(result, "sick_karens") is not None
    day2_14 = find(result, "sick_day2_14")
    assert day2_14 is not None
    assert day2_14["quantity"] == 5  # days 1-5 of the segment, day one included
    assert result["flagFkReporting"] is False

  def test_flags_lakarintyg_when_day_8_reached(self) -> None:
    result = derive(period_days=days([(f"2026-04-{6 + i:02d}", "sick") for i in range(9)]))
    assert result["flagLakarintyg"] is True

  def test_flags_fk_reporting_when_segment_passes_day_14(self) -> None:
    result = derive(period_days=days([(f"2026-04-{6 + i:02d}", "sick") for i in range(16)]))
    assert result["flagFkReporting"] is True
    day15 = find(result, "sick_day15_plus")
    assert day15 is not None
    assert day15["quantity"] == 2  # days 15, 16

  def test_suppresses_karens_via_aterinsjuknande_when_segment_started_in_lookback(self) -> None:
    # Prior segment Apr 1-3, current sick day Apr 6 (gap 3: merged). Apr 6 is segment day 6: day-2-14, no new karens.
    result = derive(period_days=days([("2026-04-06", "sick")]), lookback_sick_dates=["2026-04-01", "2026-04-02", "2026-04-03"])
    assert find(result, "sick_karens") is None
    day2_14 = find(result, "sick_day2_14")
    assert day2_14 is not None
    assert day2_14["quantity"] == 1

  def test_suppresses_karens_when_hogriskskydd_cap_reached(self) -> None:
    # 10 prior single-day karens-eligible periods in the 12-month window: this 11th is suppressed.
    result = derive(period_days=days([("2026-04-15", "sick")]), lookback_sick_dates=_prior_month_firsts(10))
    assert find(result, "sick_karens") is None


class TestCutoverKarensPeriodsAdjustment:
  def test_suppresses_karens_when_the_adjustment_alone_reaches_the_cap(self) -> None:
    # A mid-year switcher with 10 karens periods in the previous system and no imported absence rows.
    result = derive(period_days=days([("2026-04-06", "sick")]), karens_periods_adjustment=10)
    assert find(result, "sick_karens") is None
    # Day 1 with suppressed karens is paid normal: no deduction lines at all.
    assert result["aggregated"]["sickDays"] == 1

  def test_combines_the_adjustment_with_real_lookback_segments(self) -> None:
    # 8 imported periods + adjustment 2 = 10: cap reached, karens suppressed.
    lookback = _prior_month_firsts(8)
    capped = derive(period_days=days([("2026-04-15", "sick")]), lookback_sick_dates=lookback, karens_periods_adjustment=2)
    assert find(capped, "sick_karens") is None
    # Adjustment 1 leaves the count at 9: karens still deducted.
    below = derive(period_days=days([("2026-04-15", "sick")]), lookback_sick_dates=lookback, karens_periods_adjustment=1)
    assert find(below, "sick_karens") is not None

  def test_zero_or_absent_adjustment_changes_nothing(self) -> None:
    with_zero = derive(period_days=days([("2026-04-06", "sick")]), karens_periods_adjustment=0)
    without = derive(period_days=days([("2026-04-06", "sick")]))
    assert with_zero["lineItems"] == without["lineItems"]


class TestKarensCapCarryAndPartialDays:
  def test_keeps_suppressing_karens_for_every_period_past_the_hogriskskydd_cap_in_one_month(self) -> None:
    # 10 prior single-day periods, each more than 5 days apart, inside the 12-month window: the 11th and 12th periods
    # in the month are both suppressed, and the suppressed 11th still counts toward the window.
    lookback = [_iso(date(2026, 1, 5) + timedelta(days=i * 10)) for i in range(10)]
    result = derive(lookback_sick_dates=lookback, period_days=days([("2026-07-06", "sick"), ("2026-07-20", "sick")]))
    assert of_type(result, "sick_karens") == []
    day2_14 = find(result, "sick_day2_14")
    assert day2_14 is not None and day2_14["quantity"] == 2

  # 30 000 kr, divisor 21: daily 1428.57, sjuklön/day 1142.86, karensavdrag 20 % of a week's sjuklön = 1107.69.
  def test_caps_the_karensavdrag_at_the_sjuklon_the_period_yields(self) -> None:
    # SjLL 6 §. One hour of an 8 h day: lost 178.57, sjuklön 142.86. The karens can only take the 142.86 that
    # exists, so the employee loses exactly the hour, never more.
    result = derive(period_days=[{"absence_date": "2026-07-01", "absence_type": "sick", "hours": 1}])
    karens, day_one = find(result, "sick_karens"), find(result, "sick_day2_14")
    assert karens is not None and day_one is not None
    assert karens["amount"] == -142.86
    assert day_one["quantity"] == 0.13
    assert sum(li["amount"] for li in result["lineItems"]) == pytest.approx(-178.57, abs=0.05)

  def test_carries_the_unconsumed_karens_into_the_next_month_of_the_same_period(self) -> None:
    june = derive(period_days=[{"absence_date": "2026-06-30", "absence_type": "sick", "hours": 1}])
    july = derive(
      period_days=[{"absence_date": "2026-07-01", "absence_type": "sick", "hours": 8}],
      lookback_sick_dates=["2026-06-30"],
      lookback_sick_days=[{"absence_date": "2026-06-30", "absence_type": "sick", "hours": 1}],
    )
    june_karens = find(june, "sick_karens")["amount"]  # type: ignore[index]
    july_karens = find(july, "sick_karens")["amount"]  # type: ignore[index]
    assert june_karens == -142.86
    assert july_karens == -964.83
    assert r2(june_karens + july_karens) == -1107.69

  def test_does_not_deduct_a_second_karens_when_the_lookback_day_already_absorbed_it(self) -> None:
    july = derive(period_days=[{"absence_date": "2026-07-01", "absence_type": "sick", "hours": 8}], lookback_sick_dates=["2026-06-30"])
    assert find(july, "sick_karens") is None
    assert find(july, "sick_day2_14")["quantity"] == 1  # type: ignore[index]

  @pytest.mark.parametrize("absence_type", ["vab", "parental", "unpaid_leave"])
  def test_weights_a_partial_day_by_hours_but_reports_it_as_one_day(self, absence_type: str) -> None:
    full = derive(period_days=[{"absence_date": "2026-07-01", "absence_type": absence_type, "hours": 8}])
    half = derive(period_days=[{"absence_date": "2026-07-01", "absence_type": absence_type, "hours": 4}])
    assert half["lineItems"][0]["quantity"] == 0.5
    assert half["lineItems"][0]["amount"] == pytest.approx(full["lineItems"][0]["amount"] / 2, abs=0.05)
    assert half["aggregated"] == full["aggregated"]

  def test_counts_whole_dates_not_weighted_hours_toward_the_120_day_semestergrundande_cap(self) -> None:
    # 119 dates YTD plus two half days: the first half day is date 120 and still semestergrundande, the second is
    # date 121 and is not. The weighted deduction is one day in total, split half and half.
    result = derive(
      vab_days_ytd=119,
      period_days=[
        {"absence_date": "2026-07-01", "absence_type": "vab", "hours": 4},
        {"absence_date": "2026-07-02", "absence_type": "vab", "hours": 4},
      ],
    )
    vab = of_type(result, "vab")
    assert len(vab) == 2
    assert (vab[0]["quantity"], vab[0]["is_vacation_basis"], vab[0]["description"]) == (0.5, False, "VAB (1 dagar)")
    assert (vab[1]["quantity"], vab[1]["is_vacation_basis"], vab[1]["description"]) == (0.5, True, "VAB (1 dagar, ej semestergrundande)")
    assert r2(vab[0]["amount"] + vab[1]["amount"]) == -1428.58  # 2 x r(714.285), one öre off the whole day
    assert result["aggregated"]["vabDays"] == 2

  def test_uses_the_employee_schedule_for_the_day_length_and_never_counts_more_than_a_day(self) -> None:
    six_hour_day = derive(hours_per_day=6, period_days=[{"absence_date": "2026-07-01", "absence_type": "vab", "hours": 3}])
    assert six_hour_day["lineItems"][0]["quantity"] == 0.5
    overbooked = derive(hours_per_day=6, period_days=[{"absence_date": "2026-07-01", "absence_type": "vab", "hours": 8}])
    assert overbooked["lineItems"][0]["quantity"] == 1


class TestVab:
  def test_emits_vab_line_item_with_deduction(self) -> None:
    result = derive(period_days=days([("2026-04-10", "vab"), ("2026-04-11", "vab")]))
    vab = of_type(result, "vab")
    assert len(vab) == 1
    assert vab[0]["quantity"] == 2
    assert vab[0]["amount"] == -2857.14
    assert vab[0]["description"] == "VAB (2 dagar)"
    assert vab[0]["is_vacation_basis"] is False  # at most 120 days YTD: the base keeps the pay
    assert result["aggregated"]["vabDays"] == 2

  def test_marks_vab_non_vacation_basis_when_ytd_reaches_120(self) -> None:
    result = derive(period_days=days([("2026-04-10", "vab")]), vab_days_ytd=120)
    vab = of_type(result, "vab")
    assert len(vab) == 1
    assert vab[0]["is_vacation_basis"] is True
    assert vab[0]["quantity"] == 1
    assert vab[0]["description"] == "VAB (1 dagar, ej semestergrundande)"


# SemL 17 § (VAB) and 17 a § (parental leave): 120 calendar dates. The same split rule serves both.
CAP_CASES = [
  pytest.param("VAB", "vab", "vab", "vab_days_ytd", id="VAB"),
  pytest.param("Föräldraledighet", "parental", "parental_leave", "parental_days_pregnancy_ytd", id="Föräldraledighet"),
]


@pytest.mark.parametrize(("label", "absence_type", "item_type", "ytd_key"), CAP_CASES)
class TestTheDateCapSplit:
  """deriveAbsenceLineItems: 120-date cap split ($label)."""

  @staticmethod
  def _two_dates(absence_type: str) -> list[dict[str, Any]]:
    return days([("2026-07-01", absence_type), ("2026-07-02", absence_type)])

  def test_splits_the_row_when_the_120th_date_falls_inside_the_period(self, label: str, absence_type: str, item_type: str, ytd_key: str) -> None:
    # 119 dates YTD: July 1 is date 120 (still semestergrundande), July 2 is date 121 (not).
    split = derive(**{ytd_key: 119}, period_days=self._two_dates(absence_type))
    whole = derive(**{ytd_key: 0}, period_days=self._two_dates(absence_type))
    rows = of_type(split, item_type)
    assert len(rows) == 2
    common = {
      "item_type": item_type,
      "quantity": 1,
      "amount": -1428.57,
      "is_taxable": True,
      "is_avgift_basis": True,
      "is_gross_deduction": True,
      "is_net_deduction": False,
    }
    assert rows[0] == {**common, "description": f"{label} (1 dagar)", "is_vacation_basis": False}
    assert rows[1] == {**common, "description": f"{label} (1 dagar, ej semestergrundande)", "is_vacation_basis": True}
    whole_rows = of_type(whole, item_type)
    assert len(whole_rows) == 1
    assert r2(rows[0]["amount"] + rows[1]["amount"]) == whole_rows[0]["amount"]
    # The reported date count stays the whole period.
    assert split["aggregated"] == whole["aggregated"]

  def test_keeps_one_qualifying_row_when_the_period_ends_exactly_on_date_120(self, label: str, absence_type: str, item_type: str, ytd_key: str) -> None:
    # 118 dates YTD plus two half days: dates 119 and 120, both qualify.
    result = derive(
      **{ytd_key: 118},
      period_days=[
        {"absence_date": "2026-07-01", "absence_type": absence_type, "hours": 4},
        {"absence_date": "2026-07-02", "absence_type": absence_type, "hours": 4},
      ],
    )
    rows = of_type(result, item_type)
    assert len(rows) == 1
    assert rows[0]["quantity"] == 1
    assert rows[0]["is_vacation_basis"] is False
    assert rows[0]["description"] == f"{label} (2 dagar)"

  def test_emits_one_non_qualifying_row_when_the_cap_was_already_reached(self, label: str, absence_type: str, item_type: str, ytd_key: str) -> None:
    rows = of_type(derive(**{ytd_key: 120}, period_days=days([("2026-07-01", absence_type)])), item_type)
    assert len(rows) == 1
    assert rows[0]["quantity"] == 1
    assert rows[0]["amount"] == -1428.57
    assert rows[0]["is_vacation_basis"] is True
    assert rows[0]["description"] == f"{label} (1 dagar, ej semestergrundande)"

  def test_walks_the_rows_in_date_order_regardless_of_input_order(self, label: str, absence_type: str, item_type: str, ytd_key: str) -> None:
    # July 2 (a full day) is listed first, July 1 (a half day) second. Date 120 is July 1: the qualifying half day.
    result = derive(
      **{ytd_key: 119},
      period_days=[
        {"absence_date": "2026-07-02", "absence_type": absence_type, "hours": 8},
        {"absence_date": "2026-07-01", "absence_type": absence_type, "hours": 4},
      ],
    )
    rows = of_type(result, item_type)
    assert len(rows) == 2
    assert (rows[0]["quantity"], rows[0]["is_vacation_basis"]) == (0.5, False)
    assert (rows[1]["quantity"], rows[1]["is_vacation_basis"]) == (1, True)

  def test_does_not_disturb_the_other_absence_rows(self, label: str, absence_type: str, item_type: str, ytd_key: str) -> None:
    # A sick day and an unpaid day next to a split period: the split adds exactly one row.
    other = days([("2026-07-06", "sick"), ("2026-07-07", "unpaid_leave")])
    split = derive(**{ytd_key: 119}, period_days=[*other, *self._two_dates(absence_type)])
    whole = derive(**{ytd_key: 0}, period_days=[*other, *self._two_dates(absence_type)])

    def others(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
      return [li for li in items if li["item_type"] != item_type]

    assert others(split["lineItems"]) == others(whole["lineItems"])
    assert len(split["lineItems"]) == len(whole["lineItems"]) + 1


class TestParental:
  def test_emits_parental_line_item_with_deduction(self) -> None:
    result = derive(period_days=days([("2026-04-10", "parental"), ("2026-04-11", "parental"), ("2026-04-12", "parental")]))
    parental = find(result, "parental_leave")
    assert parental is not None
    assert parental["quantity"] == 3
    assert result["aggregated"]["parentalDays"] == 3


class TestUnpaidLeave:
  def test_emits_unpaid_leave_line_item_with_a_per_day_daily_rate_deduction(self) -> None:
    result = derive(monthly_salary=42000, period_days=days([("2026-04-10", "unpaid_leave"), ("2026-04-13", "unpaid_leave")]))  # daily rate 2 000
    unpaid = find(result, "unpaid_leave")
    assert unpaid is not None
    assert unpaid["quantity"] == 2
    assert unpaid["amount"] == -4000
    # False: the engine's Step 3 absence sum already subtracts unpaid_leave; the flag would double-count in Step 4.
    assert unpaid["is_gross_deduction"] is False
    assert unpaid["is_vacation_basis"] is True
    assert result["aggregated"]["unpaidLeaveDays"] == 2


class TestEmpty:
  def test_returns_empty_result_for_no_absence(self) -> None:
    result = derive()
    assert result["lineItems"] == []
    assert result["aggregated"] == {"sickDays": 0, "vabDays": 0, "parentalDays": 0, "unpaidLeaveDays": 0}
    assert result["flagFkReporting"] is False
    assert result["flagLakarintyg"] is False


# ── company calculation conventions (api.salary.calculation_policy) ─────────────────────────────────────────────────


def weekday_rows(start: str, end: str, absence_type: str, hours: float = 8) -> list[dict[str, Any]]:
  """Mon-Fri rows between two dates, one type, same hours."""
  rows: list[dict[str, Any]] = []
  d = datetime.fromisoformat(f"{start}T00:00:00").replace(tzinfo=UTC)
  last = datetime.fromisoformat(f"{end}T00:00:00").replace(tzinfo=UTC)
  while d <= last:
    if d.weekday() < 5:
      rows.append({"absence_date": d.date().isoformat(), "absence_type": absence_type, "hours": hours})
    d += timedelta(days=1)
  return rows


def policy(**over: str) -> dict[str, str]:
  return parse_policy(over)


class TestCalculationPolicyDefaultsAreANoOp:
  def test_produces_the_identical_result_with_the_default_policy_and_schedule_inputs_supplied(self) -> None:
    period_days = [
      *weekday_rows("2026-07-01", "2026-07-03", "sick"),
      {"absence_date": "2026-07-06", "absence_type": "vab", "hours": 4},
      *weekday_rows("2026-07-07", "2026-07-08", "parental"),
      {"absence_date": "2026-07-09", "absence_type": "unpaid_leave", "hours": 8},
    ]
    plain = derive(period_days=period_days, lookback_sick_dates=["2026-06-25"])
    with_defaults = derive(
      period_days=period_days,
      lookback_sick_dates=["2026-06-25"],
      calculation_policy=DEFAULT_SALARY_CALCULATION_POLICY,
      hours_per_day=8,
      hours_per_week=40,
      workdays_per_week=5,
      period_start="2026-07-01",
      period_end="2026-07-31",
      context_days=weekday_rows("2026-08-03", "2026-08-14", "parental"),
    )
    assert with_defaults == plain


class TestSickRateAnnualHourly:
  def test_prices_sick_days_1_14_per_hour_karens_unchanged(self) -> None:
    # 30 000 kr, 40 h: timlön 173,08, sjuklön per timme 138,46. One 8 h day: lost pay 1 384,64, sjuklön 1 107,68,
    # deduction 276,96. The weekly karens (1 107,69) is capped at the sjuklön the day yields.
    one_day = [{"absence_date": "2026-07-01", "absence_type": "sick", "hours": 8}]
    result = derive(period_days=one_day, hours_per_week=40, calculation_policy=policy(sick_rate="annual_hourly"))
    assert find(result, "sick_day2_14")["amount"] == -276.96  # type: ignore[index]
    assert find(result, "sick_karens")["amount"] == -1107.68  # type: ignore[index]
    # The default convention for the same day: daily rate 1 428,57.
    plain = derive(period_days=one_day)
    assert find(plain, "sick_day2_14")["amount"] == -285.71  # type: ignore[index]
    assert find(plain, "sick_karens")["amount"] == -1107.69  # type: ignore[index]

  def test_leaves_day_15_plus_on_the_daily_rate_unless_the_calendar_long_leave_convention_is_on(self) -> None:
    lookback = [d["absence_date"] for d in weekday_rows("2026-06-01", "2026-06-30", "sick")]
    period_days = weekday_rows("2026-07-01", "2026-07-03", "sick")
    hourly = derive(period_days=period_days, lookback_sick_dates=lookback, hours_per_week=40, calculation_policy=policy(sick_rate="annual_hourly"))
    plain = derive(period_days=period_days, lookback_sick_dates=lookback)
    assert find(hourly, "sick_day15_plus")["amount"] == find(plain, "sick_day15_plus")["amount"]  # type: ignore[index]


CALENDAR = {"long_leave": "calendar_after_five_workdays"}


class TestLongLeaveCalendarAfterFiveWorkdays:
  def test_requires_a_five_day_schedule_and_a_complete_deviation_window(self) -> None:
    period_days = weekday_rows("2037-07-27", "2037-07-31", "parental")
    with pytest.raises(ValueError, match="femdagarsvecka"):
      derive(period_days=period_days, period_start="2037-07-01", period_end="2037-07-31", workdays_per_week=4, calculation_policy=policy(**CALENDAR))
    with pytest.raises(ValueError, match="avvikelseperiod"):
      derive(period_days=period_days, calculation_policy=policy(**CALENDAR))

  def test_judges_the_five_day_threshold_with_the_surrounding_context_and_leave_context_caps_it_at_the_window_end(self) -> None:
    # 63 000 kr: daily 3 000, calendar 2 071,23. Five parental workdays at the end of July, five more in early August.
    base = {
      "monthly_salary": 63000,
      "period_start": "2037-07-01",
      "period_end": "2037-07-31",
      "period_days": weekday_rows("2037-07-27", "2037-07-31", "parental"),
      "context_days": weekday_rows("2037-08-03", "2037-08-07", "parental"),
      "calculation_policy": policy(**CALENDAR),
    }
    # Ten working days in all: calendar rate on the five in-window days.
    assert derive(**base)["lineItems"][0]["amount"] == -10356.15
    # Only days through the window end count: a five-day episode, daily rate.
    capped = policy(**CALENDAR, leave_context="through_deviation_end")
    assert derive(**{**base, "calculation_policy": capped})["lineItems"][0]["amount"] == -15000
    # Prior-month context is before the window end and still counts.
    early = derive(
      **{
        **base,
        "period_days": weekday_rows("2037-07-01", "2037-07-03", "parental"),
        "context_days": weekday_rows("2037-06-22", "2037-06-30", "parental"),
        "calculation_policy": capped,
      }
    )
    assert early["lineItems"][0]["amount"] == -6213.69

  def test_prices_a_short_episode_exactly_as_the_default_convention_does(self) -> None:
    period_days = weekday_rows("2037-07-13", "2037-07-17", "unpaid_leave")
    with_policy = derive(period_days=period_days, period_start="2037-07-01", period_end="2037-07-31", calculation_policy=policy(**CALENDAR))
    assert with_policy["lineItems"] == derive(period_days=period_days)["lineItems"]

  def test_prices_unpaid_leave_longer_than_five_working_days_per_calendar_day(self) -> None:
    # 30 000 kr: calendar rate 986,30; Mon 6 to Fri 17 July = 12 calendar days.
    result = derive(
      period_days=weekday_rows("2037-07-06", "2037-07-17", "unpaid_leave"),
      period_start="2037-07-01",
      period_end="2037-07-31",
      calculation_policy=policy(**CALENDAR),
    )
    assert len(result["lineItems"]) == 1
    assert result["lineItems"][0]["amount"] == -11835.6
    assert result["lineItems"][0]["quantity"] == 10

  def test_shares_one_calendar_rate_total_over_the_120_date_parental_split_by_weighted_days(self) -> None:
    result = derive(
      period_days=weekday_rows("2037-07-27", "2037-07-31", "parental"),
      context_days=weekday_rows("2037-08-03", "2037-08-07", "parental"),
      parental_days_pregnancy_ytd=118,
      period_start="2037-07-01",
      period_end="2037-07-31",
      calculation_policy=policy(**CALENDAR),
    )
    # 30 000 kr: five calendar days at 986,30 = 4 931,50 in all.
    parental = of_type(result, "parental_leave")
    assert len(parental) == 2
    assert (parental[0]["is_vacation_basis"], parental[0]["amount"]) == (False, -1972.6)
    assert (parental[1]["is_vacation_basis"], parental[1]["amount"]) == (True, -2958.9)
    assert r2(parental[0]["amount"] + parental[1]["amount"]) == -4931.5

  def test_prices_sick_day_15_plus_per_calendar_day_from_its_first_day_keeping_partial_extents_continuous(self) -> None:
    # 48 000 kr: calendar rate 1 578,08. Sick every day of June (6 h) and July (6 h the first four days, then 1 h):
    # all of July is Försäkringskassan time, 4 days at 3/4 + 27 days at 1/8, and the karens was consumed in June.
    lookback = [f"2037-06-{i + 1:02d}" for i in range(30)]
    period_days = [{"absence_date": f"2037-07-{i + 1:02d}", "absence_type": "sick", "hours": 6 if i < 4 else 1} for i in range(31)]
    result = derive(
      monthly_salary=48000,
      period_days=period_days,
      lookback_sick_dates=lookback,
      lookback_sick_days=[{"absence_date": d, "absence_type": "sick", "hours": 6} for d in lookback],
      period_start="2037-07-01",
      period_end="2037-07-31",
      calculation_policy=policy(**CALENDAR),
    )
    assert find(result, "sick_day15_plus")["amount"] == -10060.26  # type: ignore[index]
    assert find(result, "sick_karens") is None

  def test_separates_a_long_forsakringskassan_episode_from_a_new_employer_paid_episode_in_one_month(self) -> None:
    # Hourly sick rate. 48 000 kr, 3 h rows: June on sick leave, July 1-10 still day 15+, then a new sjuklöneperiod
    # from Monday 27 July with its own karens.
    prior = weekday_rows("2037-06-01", "2037-06-30", "sick", 3)
    result = derive(
      monthly_salary=48000,
      period_start="2037-07-01",
      period_end="2037-07-31",
      calculation_policy=policy(**CALENDAR, sick_rate="annual_hourly"),
      hours_per_week=40,
      lookback_sick_dates=[d["absence_date"] for d in prior],
      lookback_sick_days=prior,
      period_days=[*weekday_rows("2037-07-01", "2037-07-10", "sick", 3), *weekday_rows("2037-07-27", "2037-07-31", "sick", 3)],
    )
    assert find(result, "sick_day15_plus")["amount"] == -5917.8  # type: ignore[index]
    assert find(result, "sick_day2_14")["amount"] == -830.7  # type: ignore[index]
    assert find(result, "sick_karens")["amount"] == -1772.31  # type: ignore[index]


WEDNESDAYS = ["2026-09-02", "2026-09-09", "2026-09-16", "2026-09-23", "2026-09-30"]


def one_day_a_week(**over: Any) -> dict[str, Any]:
  """4 h on one day a week, 10 000 a month (degree 100 with the actual pay), sick on five consecutive Wednesdays."""
  base: dict[str, Any] = {
    "monthly_salary": 10000,
    "period_days": [{"absence_date": d, "absence_type": "sick", "hours": 4} for d in WEDNESDAYS],
    "hours_per_day": 4,
    "hours_per_week": 4,
    "workdays_per_week": 1,
    "daily_divisor": 4.33,
  }
  return derive(**{**base, **over})


class TestOneWorkingDayAWeekContinuouslySick:
  """#2876: one illness, one sjuklöneperiod."""

  def test_is_one_sjukloneperiod_with_one_karensavdrag_sjuklon_to_day_14_and_full_deduction_from_day_15(self) -> None:
    result = one_day_a_week()
    karens = of_type(result, "sick_karens")
    assert len(karens) == 1
    assert karens[0]["description"] == "Karensavdrag (2026-09-02)"
    # 20 % of one week's sjuklön on 10 000: r(r(10000 x 12 / 52 x 0.8) x 0.2).
    assert karens[0]["amount"] == -369.23
    # 2 and 9 September are segment days 1 and 8: sjuklön. 16, 23 and 30 September are days 15, 22 and 29.
    assert find(result, "sick_day2_14")["quantity"] == 2  # type: ignore[index]
    day15 = find(result, "sick_day15_plus")
    assert day15 is not None
    assert day15["quantity"] == 3
    # Three full days at 10000 / 4.33.
    assert day15["amount"] == pytest.approx(-3 * (10000 / 4.33), abs=0.5)
    assert result["flagLakarintyg"] is True
    assert result["flagFkReporting"] is True

  def test_was_five_periods_with_five_karensavdrag_under_the_fixed_five_day_rule(self) -> None:
    # Regression proof.
    result = one_day_a_week(workdays_per_week=5)
    assert len(of_type(result, "sick_karens")) == 5
    assert find(result, "sick_day15_plus") is None

  def test_continues_a_period_that_began_in_the_previous_month_without_a_new_karensavdrag(self) -> None:
    # First sick Wednesday 26 August (lookback): 2 September is day 8 of the same period.
    result = one_day_a_week(
      lookback_sick_dates=["2026-08-26"],
      lookback_sick_days=[{"absence_date": "2026-08-26", "absence_type": "sick", "hours": 4}],
    )
    assert of_type(result, "sick_karens") == []
    # 2 September only (day 8); 9 September is day 15.
    assert find(result, "sick_day2_14")["quantity"] == 1  # type: ignore[index]
    assert find(result, "sick_day15_plus")["quantity"] == 4  # type: ignore[index]

  def test_a_skipped_working_day_she_worked_still_starts_a_new_period(self) -> None:
    result = one_day_a_week(period_days=[{"absence_date": d, "absence_type": "sick", "hours": 4} for d in ("2026-09-02", "2026-09-16")])
    assert len(of_type(result, "sick_karens")) == 2
