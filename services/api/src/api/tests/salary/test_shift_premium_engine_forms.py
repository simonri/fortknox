"""Port of src/lib/salary/__tests__/shift-premium-engine-forms.test.ts (19 cases).

Amount forms, validity and overlap of the shift-premium engine, pinned to the kollektivavtal texts they were built from.
Every figure was read by Accounted from the agreement text extracts the feature was specified against (file and line in
each test's comment):

  almega_service.txt  Almega Tjänsteföretag, tjänstemän (Unionen)
  teknik_tjm.txt      Teknikavtalet, tjänstemän
  handels_da.txt      Detaljhandelsavtalet (Handels)
  grona.txt           Gröna riksavtalet / Visita-HRF
  bygg.txt            Byggavtalet
"""

from typing import Any

import pytest
from api.salary.shift_premium_engine import PremiumPayBasis, compute_premium_lines, premium_pay_basis, price_rule, rule_valid_on
from api.tax import service as tax
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.owner_fakes import is_swedish_holiday_iso

WEEKDAYS = [1, 2, 3, 4, 5]


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax, "is_swedish_holiday_iso", is_swedish_holiday_iso)


def rule(rule_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "id": rule_id,
    "company_id": "co-1",
    "name": "",
    "applies_to_all_employees": True,
    "applies_to_employee_ids": [],
    "day_of_week": [1, 2, 3, 4, 5, 6, 7],
    "start_time": "00:00",
    "end_time": "00:00",
    "amount_form": "percent_of_hourly",
    "premium_percent": None,
    "monthly_divisor": None,
    "sek_per_hour": None,
    "hourly_divisor": None,
    "valid_from": "2025-01-01",
    "valid_to": None,
    "item_type": "ob_weekday_evening",
    "priority": 0,
    "is_active": True,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
    "created_by": None,
    **overrides,
  }


def monthly(full_time: float, degree: float = 100) -> PremiumPayBasis:
  return premium_pay_basis({"salary_type": "monthly", "hourly_rate": None, "monthly_salary": full_time, "employment_degree": degree})


def hourly(rate: float) -> PremiumPayBasis:
  return premium_pay_basis({"salary_type": "hourly", "hourly_rate": rate, "monthly_salary": None, "employment_degree": 100})


def run(pay: PremiumPayBasis, rules: list[dict[str, Any]], *days: tuple[str, str, str]) -> list[dict[str, Any]]:
  return compute_premium_lines(
    employee_id="emp-1",
    base_hourly_rate=pay.hourly_rate,
    monthly_salary=pay.monthly_salary,
    worked_days=[{"hours": 8, "work_date": d, "start_time": start, "end_time": end} for d, start, end in days],
    rules=rules,
  )


def picked(lines: list[dict[str, Any]], *keys: str) -> list[tuple[Any, ...]]:
  return [tuple(line[k] for k in keys) for line in lines]


class TestMonthlyDivisorAlmegaTjansteforetag:
  # almega_service.txt:504-505: kvälls- och nattetid kl 18-06, månadslönen / 480.
  EVENING = rule(
    "almega-kvall", name="OB kväll", day_of_week=WEEKDAYS, start_time="18:00", end_time="06:00", amount_form="monthly_divisor", monthly_divisor=480
  )

  def test_pays_manadslonen_over_480_per_hour(self) -> None:
    # 2026-05-25 is a Monday.
    lines = run(monthly(40000), [self.EVENING], ("2026-05-25", "18:00", "21:00"))
    assert picked(lines, "hours", "amount") == [(3, 250)]
    expected = {
      "amount_form": "monthly_divisor",
      "monthly_divisor": 480,
      "base": {"kind": "monthly_salary", "amount": 40000},
      "rate_per_hour": 83.33,
    }
    assert {k: lines[0]["basis"][k] for k in expected} == expected

  def test_wraps_past_midnight(self) -> None:
    lines = run(monthly(40000), [self.EVENING], ("2026-05-25", "22:00", "04:00"))
    # 40 000 x 6 / 480 = 500
    assert picked(lines, "hours", "amount") == [(6, 500)]

  def test_weekend_over_300_and_storhelg_over_150_on_a_holiday(self) -> None:
    # almega_service.txt:507-511 (sön- och helgdagstid, / 300) and 513-520 (storhelg, / 150).
    weekend = rule(
      "almega-helg", day_of_week=[6, 7], start_time="06:00", end_time="00:00", amount_form="monthly_divisor", monthly_divisor=300, item_type="ob_weekend"
    )
    storhelg = rule("almega-storhelg", amount_form="monthly_divisor", monthly_divisor=150, item_type="ob_holiday", priority=10)
    # 2026-05-23 is a plain Saturday; 2026-12-25 (juldagen) a Friday.
    lines = run(monthly(40000), [weekend, storhelg], ("2026-05-23", "10:00", "14:00"), ("2026-12-25", "08:00", "16:00"))
    assert picked(lines, "workDate", "sourceRuleId", "hours", "amount") == [
      # 40 000 x 4 / 300 = 533.333...
      ("2026-05-23", "almega-helg", 4, 533.33),
      # 40 000 x 8 / 150 = 2 133.333...
      ("2026-12-25", "almega-storhelg", 8, 2133.33),
    ]

  def test_overtid_over_94_uses_the_full_time_salary_of_a_part_timer_ob_over_480_the_actual_one(self) -> None:
    # almega_service.txt:394-405 (övertid / 94 kl 06-20 helgfria mån-fre, / 72 annan tid) and :408-409 (the part-timer's
    # månadslön is raised to full time for those divisors).
    overtime = rule(
      "almega-overtid-94",
      day_of_week=WEEKDAYS,
      start_time="17:00",
      end_time="20:00",
      amount_form="monthly_divisor",
      monthly_divisor=94,
      item_type="overtime_50",
      priority=10,
    )
    lines = run(monthly(40000, 50), [overtime, self.EVENING], ("2026-05-25", "17:00", "21:00"))
    assert picked(lines, "sourceRuleId", "hours", "amount") == [
      # OB 20:00-21:00 on the actual 20 000 kr: 20 000 x 1 / 480 = 41.666...
      ("almega-kvall", 1, 41.67),
      # Övertid 17:00-20:00 on the full-time 40 000 kr: 40 000 x 3 / 94 = 1 276.595...
      ("almega-overtid-94", 3, 1276.6),
    ]
    assert lines[1]["basis"]["base"] == {"kind": "full_time_monthly_salary", "amount": 40000}

  def test_does_not_apply_to_an_hourly_paid_employee_a_lower_rule_wins_their_minutes(self) -> None:
    fallback = rule("percent-fallback", day_of_week=WEEKDAYS, start_time="18:00", end_time="22:00", premium_percent=50, priority=-1)
    lines = run(hourly(200), [self.EVENING, fallback], ("2026-05-25", "18:00", "20:00"))
    assert picked(lines, "sourceRuleId", "amount") == [("percent-fallback", 200)]
    assert price_rule(self.EVENING, hourly(200)) is None


class TestMonthlyDivisorTeknikavtaletTjansteman:
  # teknik_tjm.txt:2686-2692: förskjuten arbetstid kl 18-24 / 600, kl 00-07 / 400.
  LATE_EVENING = rule("teknik-18-24", day_of_week=WEEKDAYS, start_time="18:00", end_time="00:00", amount_form="monthly_divisor", monthly_divisor=600)
  NIGHT = rule("teknik-00-07", start_time="00:00", end_time="07:00", amount_form="monthly_divisor", monthly_divisor=400, item_type="ob_night")

  def test_splits_a_shift_over_midnight_between_600_and_400(self) -> None:
    # Monday 20:00 to Tuesday 03:00.
    lines = run(monthly(30000), [self.LATE_EVENING, self.NIGHT], ("2026-05-25", "20:00", "03:00"))
    assert picked(lines, "sourceRuleId", "workDate", "hours", "amount") == [
      # 30 000 x 3 / 400 = 225, still on the Monday's line
      ("teknik-00-07", "2026-05-25", 3, 225),
      # 30 000 x 4 / 600 = 200
      ("teknik-18-24", "2026-05-25", 4, 200),
    ]

  def test_never_pays_ob_and_overtid_for_the_same_hour(self) -> None:
    # teknik_tjm.txt:2717-2718: förskjuten arbetstid and övertid cannot both be paid; övertid / 72
    # (teknik_tjm.txt:1300-1301) is the higher-priority rule.
    overtime = rule(
      "teknik-overtid-72",
      day_of_week=WEEKDAYS,
      start_time="20:00",
      end_time="00:00",
      amount_form="monthly_divisor",
      monthly_divisor=72,
      item_type="overtime_100",
      priority=10,
    )
    lines = run(monthly(30000), [self.LATE_EVENING, overtime], ("2026-05-25", "18:00", "22:00"))
    assert sum(line["hours"] for line in lines) == 4
    assert picked(lines, "sourceRuleId", "hours", "amount") == [
      ("teknik-18-24", 2, 100),
      # 30 000 x 2 / 72 = 833.333...
      ("teknik-overtid-72", 2, 833.33),
    ]


class TestPercentOfHourlyWithTheAgreementDivisorHandels:
  # handels_da.txt:1395-1401: 50 % kl 18.15-20.00, 70 % after 20.00 (mån-fre); handels_da.txt:1404-1405: on the timlön
  # 1/166 of the månadslön.
  OB50 = rule("handels-50", day_of_week=WEEKDAYS, start_time="18:15", end_time="20:00", premium_percent=50, hourly_divisor=166)
  OB70 = rule("handels-70", day_of_week=WEEKDAYS, start_time="20:00", end_time="00:00", premium_percent=70, hourly_divisor=166)

  def test_prices_a_monthly_paid_hour_as_manadslon_over_166(self) -> None:
    # 33 200 / 166 = 200 kr timlön.
    lines = run(monthly(33200), [self.OB50, self.OB70], ("2026-05-25", "18:00", "21:00"))
    assert picked(lines, "sourceRuleId", "hours", "amount") == [
      # 18:15-20:00 = 1.75 h x 200 x 50 % = 175
      ("handels-50", 1.75, 175),
      # 20:00-21:00 = 1 h x 200 x 70 % = 140
      ("handels-70", 1, 140),
    ]

  def test_a_part_timer_is_priced_on_the_full_time_salary_over_166(self) -> None:
    # handels_da.txt:1168-1169 (13.2 B 5): timlön = 38,25 x månadslön / (166 x timmar per vecka), which for a part-timer
    # on full-time 33 200 is still 200 kr.
    lines = run(monthly(33200, 50), [self.OB50], ("2026-05-25", "18:15", "20:00"))
    assert lines[0]["amount"] == 175

  def test_an_hourly_paid_employee_keeps_their_own_timlon(self) -> None:
    lines = run(hourly(180), [self.OB50], ("2026-05-25", "18:15", "20:00"))
    # 1.75 h x 180 x 50 % = 157.5
    assert lines[0]["amount"] == 157.5
    assert lines[0]["basis"]["base"] == {"kind": "hourly_rate", "amount": 180}

  def test_only_the_highest_percentage_applies_when_ob_and_overtid_meet_at_equal_priority(self) -> None:
    # handels_da.txt:1409-1411 and 1471-1473: only the procentuellt sett högsta ersättningen.
    sunday_ob = rule("handels-sondag-100", day_of_week=[7], premium_percent=100, hourly_divisor=166, item_type="ob_weekend")
    overtime70 = rule("handels-overtid-70", day_of_week=[6, 7], premium_percent=70, hourly_divisor=166, item_type="overtime_50")
    # 2026-05-24 is a Sunday.
    sunday = ("2026-05-24", "10:00", "12:00")
    assert picked(run(monthly(33200), [overtime70, sunday_ob], sunday), "sourceRuleId", "amount") == [("handels-sondag-100", 400)]

    # Same priority across forms: the rate per hour decides, not the percent. 450 kr per hour beats 100 % of 200 kr.
    fixed = rule("fixed-45", day_of_week=[7], amount_form="sek_per_hour", sek_per_hour=450, item_type="ob_weekend")
    assert picked(run(monthly(33200), [sunday_ob, fixed], sunday), "sourceRuleId", "amount") == [("fixed-45", 900)]

  def test_pays_the_overtid_step_of_2026_04_01_per_day_inside_one_pay_period(self) -> None:
    # handels_da.txt:1476-1482 (50 % to 2026-03-31) and 1496-1510 (35 % from 2026-04-01).
    before = rule(
      "handels-overtid-50",
      day_of_week=WEEKDAYS,
      start_time="18:00",
      end_time="20:00",
      premium_percent=50,
      hourly_divisor=166,
      item_type="overtime_50",
      valid_from="2025-04-01",
      valid_to="2026-03-31",
    )
    after = {**before, "id": "handels-overtid-35", "premium_percent": 35, "valid_from": "2026-04-01", "valid_to": None}
    # Tuesday 2026-03-31 and Wednesday 2026-04-01.
    lines = run(monthly(33200), [before, after], ("2026-03-31", "18:00", "20:00"), ("2026-04-01", "18:00", "20:00"))
    assert picked(lines, "workDate", "sourceRuleId", "amount") == [("2026-03-31", "handels-overtid-50", 200), ("2026-04-01", "handels-overtid-35", 140)]


class TestSekPerHourGronaRiksavtalet:
  # grona.txt:761-770: OB mån-fre kl 20.00-06.00, 26:79 kr/timme from 2025-04-01, 27:59 from 2026-04-01.
  OB2025 = rule(
    "grona-ob-2025",
    day_of_week=WEEKDAYS,
    start_time="20:00",
    end_time="06:00",
    amount_form="sek_per_hour",
    sek_per_hour=26.79,
    valid_from="2025-04-01",
    valid_to="2026-03-31",
  )
  OB2026 = {**OB2025, "id": "grona-ob-2026", "sek_per_hour": 27.59, "valid_from": "2026-04-01", "valid_to": None}

  def test_pays_the_rate_valid_on_each_worked_date_also_across_midnight(self) -> None:
    lines = run(
      hourly(165),
      [self.OB2025, self.OB2026],
      # Monday 2026-03-30: 3 h x 26.79 = 80.37
      ("2026-03-30", "20:00", "23:00"),
      # Tuesday 2026-03-31 22:00 to Wednesday 02:00: 2 h at 26.79 before midnight, 2 h at 27.59 after it (the work is done
      # on 2026-04-01).
      ("2026-03-31", "22:00", "02:00"),
      # Thursday 2026-04-02: 3 h x 27.59 = 82.77
      ("2026-04-02", "20:00", "23:00"),
    )
    assert picked(lines, "workDate", "sourceRuleId", "hours", "amount") == [
      ("2026-03-30", "grona-ob-2025", 3, 80.37),
      ("2026-03-31", "grona-ob-2025", 2, 53.58),
      ("2026-03-31", "grona-ob-2026", 2, 55.18),
      ("2026-04-02", "grona-ob-2026", 3, 82.77),
    ]
    expected = {"amount_form": "sek_per_hour", "sek_per_hour": 27.59, "base": {"kind": "none", "amount": None}}
    assert {k: lines[3]["basis"][k] for k in expected} == expected

  def test_natt_ob_paid_on_top_of_ob_is_one_combined_rule_with_a_higher_priority(self) -> None:
    # grona.txt:774-779: natt-OB kl 01.00-06.00 is paid utöver (on top of) punkt 1, 24:31 kr/timme from 2026-04-01. One
    # winner per minute, so the night hours carry the sum: 27.59 + 24.31 = 51.90.
    night_combined = rule(
      "grona-natt-2026",
      start_time="01:00",
      end_time="06:00",
      amount_form="sek_per_hour",
      sek_per_hour=51.9,
      item_type="ob_night",
      valid_from="2026-04-01",
      priority=1,
    )
    # Monday 2026-05-25 22:00 to Tuesday 03:00.
    lines = run(hourly(165), [self.OB2026, night_combined], ("2026-05-25", "22:00", "03:00"))
    assert picked(lines, "sourceRuleId", "hours", "amount") == [
      # 01:00-03:00 = 2 h x 51.90 = 103.80
      ("grona-natt-2026", 2, 103.8),
      # 22:00-01:00 = 3 h x 27.59 = 82.77
      ("grona-ob-2026", 3, 82.77),
    ]


class TestOverlapByggavtaletNoObOnOvertimeHours:
  def test_gives_the_overlapping_hour_to_overtid_only(self) -> None:
    # bygg.txt:975 (OB-ersättning utges inte vid övertidsarbete), 979-987 (OB 2 = 40 % kl 18-22 mån-fre) and the övertid
    # table after it (övertid B = 50 % kl 17-19).
    ob2 = rule("bygg-ob2", day_of_week=WEEKDAYS, start_time="18:00", end_time="22:00", premium_percent=40)
    overtime_b = rule("bygg-overtid-b", day_of_week=WEEKDAYS, start_time="17:00", end_time="19:00", premium_percent=50, item_type="overtime_50", priority=10)
    lines = run(hourly(250), [ob2, overtime_b], ("2026-05-25", "17:00", "21:00"))
    assert picked(lines, "sourceRuleId", "hours", "amount") == [
      # OB 2 only on 19:00-21:00: 2 h x 250 x 40 % = 200
      ("bygg-ob2", 2, 200),
      # Övertid B on 17:00-19:00: 2 h x 250 x 50 % = 250
      ("bygg-overtid-b", 2, 250),
    ]


class TestValidityAndDeterminism:
  def test_judges_the_holiday_gate_on_the_date_the_minutes_fall_on(self) -> None:
    # Annandag jul 2026 is a Saturday; the Sunday after it is no holiday.
    holiday = rule("helgdag", premium_percent=100, item_type="ob_holiday")
    assert picked(run(hourly(200), [holiday], ("2026-12-26", "22:00", "04:00")), "hours", "amount") == [(2, 400)]

  def test_a_rule_outside_its_validity_pays_nothing(self) -> None:
    ended = rule("ended", premium_percent=50, valid_from="2025-01-01", valid_to="2026-04-30")
    not_yet = rule("not-yet", premium_percent=50, valid_from="2026-06-01")
    assert run(monthly(30000), [ended, not_yet], ("2026-05-25", "18:00", "20:00")) == []
    assert rule_valid_on({"valid_from": None, "valid_to": None}, "1999-01-01") is True
    assert rule_valid_on({"valid_from": "2026-04-01", "valid_to": "2026-04-01"}, "2026-04-01") is True

  def test_breaks_a_full_tie_by_rule_id_whatever_order_the_rules_come_in(self) -> None:
    a = rule("a-rule", premium_percent=50, item_type="ob_weekend")
    b = rule("b-rule", premium_percent=50, item_type="ob_night")
    day = ("2026-05-23", "10:00", "12:00")
    ab = run(monthly(30000), [a, b], day)
    assert ab == run(monthly(30000), [b, a], day)
    assert picked(ab, "sourceRuleId") == [("a-rule",)]

  def test_a_sek_per_hour_rule_pays_even_when_the_employee_has_no_salary_registered(self) -> None:
    fixed = rule("fixed", amount_form="sek_per_hour", sek_per_hour=30)
    assert picked(run(monthly(0), [fixed], ("2026-05-25", "18:00", "20:00")), "amount") == [(60,)]
