"""Port of src/lib/salary/__tests__/day-value-sek.test.ts (7 cases): day_value_sek is the one day valuation shared by
the semesterårsavslut, the MCP vacation-balance tool and the v1 vacation-balance route. A kollektivavtal semesterlön
rate must reach all three through it."""

from typing import Any, ClassVar

from api.salary.semesterberedning import day_value_sek

MONTHLY_PROCENT: dict[str, Any] = {
  "vacation_rule": "procentregeln",
  "vacation_days_per_year": 25,
  "vacation_pay_rate": None,
  "salary_type": "monthly",
  "monthly_salary": 30000,
  "employment_degree": 100,
  "hourly_rate": None,
  "hours_per_week": 40,
  "workdays_per_week": 5,
}


class TestDayValueSek:
  def test_monthly_procentregeln_at_the_statutory_12_percent(self) -> None:
    # 30000 x 12 x 0.12 / 25 = 1728
    assert day_value_sek(MONTHLY_PROCENT) == 1728

  def test_monthly_procentregeln_at_a_kollektivavtal_13_5_percent(self) -> None:
    # 30000 x 12 x 0.135 / 25 = 1944
    assert day_value_sek({**MONTHLY_PROCENT, "vacation_pay_rate": 0.135}) == 1944

  def test_hourly_procentregeln_at_a_kollektivavtal_13_5_percent(self) -> None:
    # 200 x 40 x 52 x 0.135 / 25 = 2246.4
    hourly = {**MONTHLY_PROCENT, "salary_type": "hourly", "monthly_salary": None, "hourly_rate": 200, "vacation_pay_rate": 0.135}
    assert day_value_sek(hourly) == 2246.4

  def test_sammaloneregeln_ignores_the_kollektivavtal_rate(self) -> None:
    without_rate = day_value_sek({**MONTHLY_PROCENT, "vacation_rule": "sammaloneregeln"})
    with_rate = day_value_sek({**MONTHLY_PROCENT, "vacation_rule": "sammaloneregeln", "vacation_pay_rate": 0.135})
    # 30000 / 21 + 30000 x 0.0043 = 1557.57
    assert without_rate == 1557.57
    assert with_rate == without_rate

  def test_sammaloneregeln_values_the_day_at_the_employees_own_tillagg_rate(self) -> None:
    # 30000 / 21 + 30000 x 0.008 = 1668.57
    assert day_value_sek({**MONTHLY_PROCENT, "vacation_rule": "sammaloneregeln", "semestertillagg_rate": 0.008}) == 1668.57
    # null falls back to the statutory 0.43 %.
    assert day_value_sek({**MONTHLY_PROCENT, "vacation_rule": "sammaloneregeln", "semestertillagg_rate": None}) == 1557.57

  class TestAShortWeek:
    """The value is per paid day, the unit the ledger counts."""

    FOUR_DAYS: ClassVar[dict[str, Any]] = {**MONTHLY_PROCENT, "employment_degree": 80, "workdays_per_week": 4}

    def test_sammaloneregeln_spreads_the_dagslon_of_a_day_off_over_the_paid_days_it_uses(self) -> None:
      # 24000 / 17.33 per day off, over 1.25 paid days, + 24000 x 0.0043: 1107.91 + 103.20. Twenty days off and 25 paid
      # days of tillägg come to the same 30 277 kr either way.
      assert day_value_sek({**self.FOUR_DAYS, "vacation_rule": "sammaloneregeln"}) == 1211.11

    def test_procentregeln_already_divides_by_the_paid_days_and_is_unchanged(self) -> None:
      # 24000 x 12 x 0.12 / 25 = 1382.4
      assert day_value_sek(self.FOUR_DAYS) == 1382.4
