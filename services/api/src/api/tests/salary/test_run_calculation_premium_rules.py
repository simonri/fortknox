"""Port of src/lib/salary/__tests__/run-calculation-premium-rules.test.ts (2 cases): the premium rules through the real
calculation, on real rows: the amount forms, a rate step inside the pay period, and the provenance every derived OB
line carries (salary_line_items.source_premium_rule_id and premium_basis). The engine's arithmetic itself is pinned by
test_shift_premium_engine.py."""

from typing import Any

import pytest
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, line, payroll_db, premium_rule, roster_row, worked

__all__ = ["payroll_db"]

pytestmark = pytest.mark.asyncio

RUN = "run-premium-2026-04"


def weekend_rule(rule_id: str, sek_per_hour: float, **fields: Any) -> Row:
  return premium_rule(
    rule_id, "OB helg", [6, 7], "00:00:00", "00:00:00", None, "ob_weekend", 0, amount_form="sek_per_hour", sek_per_hour=sek_per_hour, **fields
  )


def seed() -> dict[str, list[Row]]:
  anna = employee("emp-anna", monthly_salary=40000)
  timo = employee("emp-timo", salary_type="hourly", monthly_salary=None, hourly_rate=200)
  return {
    "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN, 2026, 4, "2026-04-25")],
    "employees": [anna, timo],
    "salary_run_employees": [roster_row(RUN, anna), roster_row(RUN, timo)],
    "salary_line_items": [
      line(f"sre-{RUN}-emp-anna", "li-anna-base", "monthly_salary", "Grundlön", 40000),
      line(f"sre-{RUN}-emp-timo", "li-timo-base", "hourly_salary", "Timlön", 0),
    ],
    "salary_worked_days": [
      *worked(
        "emp-anna",
        [
          # Tuesday: 3 h in the Almega evening window.
          ("2026-04-07", 8, "13:00:00", "21:00:00"),
          # Two Saturdays either side of the rate step on 2026-04-15.
          ("2026-04-11", 4, "10:00:00", "14:00:00"),
          ("2026-04-18", 4, "10:00:00", "14:00:00"),
        ],
      ),
      *worked("emp-timo", [("2026-04-07", 8, "13:00:00", "21:00:00")]),
    ],
    "shift_premium_rules": [
      # Almega Tjänsteföretag kvälls- och nattetid: månadslönen / 480.
      premium_rule(
        "rule-almega-kvall",
        "OB kväll",
        [1, 2, 3, 4, 5],
        "18:00:00",
        "06:00:00",
        None,
        "ob_weekday_evening",
        0,
        amount_form="monthly_divisor",
        monthly_divisor=480,
        valid_from="2025-04-01",
      ),
      # A fixed weekend amount that steps up inside the pay period.
      weekend_rule("rule-helg-old", 26.79, valid_from="2025-04-01", valid_to="2026-04-14"),
      weekend_rule("rule-helg-new", 27.59, valid_from="2026-04-15"),
    ],
  }


class TestRunSalaryCalculationWithPremiumRules:
  async def test_prices_each_form_follows_the_rate_step_per_day_and_stamps_every_line_with_its_rule(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(seed())
    result = await payroll_db.calculate(RUN)
    assert result.ok, result.details

    # In payslip order: by worked date (sort_order 300 + n).
    premium_lines = [li for li in await payroll_db.lines(f"sre-{RUN}-emp-anna") if li["source_premium_rule_id"]]
    assert [(li["source_premium_rule_id"], li["description"], li["quantity"], li["amount"]) for li in premium_lines] == [
      # 40 000 x 3 / 480 = 250
      ("rule-almega-kvall", "OB kväll (2026-04-07, 3 h)", 3, 250),
      # 4 h x 26.79 = 107.16 on the Saturday before the step
      ("rule-helg-old", "OB helg (2026-04-11, 4 h)", 4, 107.16),
      # 4 h x 27.59 = 110.36 on the Saturday after it
      ("rule-helg-new", "OB helg (2026-04-18, 4 h)", 4, 110.36),
    ]
    basis = premium_lines[0]["premium_basis"]
    expected = {
      "v": 1,
      "rule_id": "rule-almega-kvall",
      "amount_form": "monthly_divisor",
      "monthly_divisor": 480,
      "rate_per_hour": 83.33,
      "work_date": "2026-04-07",
      "hours": 3,
    }
    assert {key: basis[key] for key in expected} == expected
    assert (basis["base"]["kind"], basis["base"]["amount"]) == ("monthly_salary", 40000)

    # The hourly-paid employee is outside the monthly_divisor rule: no OB line, and the calculation still succeeds.
    assert [li for li in await payroll_db.lines(f"sre-{RUN}-emp-timo") if li["source_premium_rule_id"]] == []

    # 40 000 + 250 + 107.16 + 110.36
    assert (await payroll_db.one("salary_run_employees", f"sre-{RUN}-emp-anna"))["gross_salary"] == 40467.52

  async def test_replaces_the_derived_premium_lines_on_a_recalculation_instead_of_adding_to_them(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(seed())
    assert (await payroll_db.calculate(RUN)).ok
    assert (await payroll_db.calculate(RUN)).ok
    assert len([li for li in await payroll_db.rows("salary_line_items") if li["source_premium_rule_id"]]) == 3
