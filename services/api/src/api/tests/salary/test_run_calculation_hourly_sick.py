"""Port of src/lib/salary/__tests__/run-calculation-hourly-sick.test.ts (2 cases): hourly sick pay through the real
orchestration (accounted#60 part A, SjLL 6 §).

An hourly employee's base pay is timlön × worked hours, so the hours they were sick were never in it: sick days 1-14
must ADD 80 % of timlön × the sick hours, less the karensavdrag. They used to be priced from monthly_salary, which is 0
for timlön (0 kr sjuklön), or a stale monthly salary left from before a switch to hourly pay (a deduction off timlön)."""

import re
from typing import Any

import pytest
from api.salary import run_calculation
from api.tests.salary.payroll_fixtures import PayrollDb, Row, absence, draft_run, employee, hourly_line, line, payroll_db, roster_row, worked

__all__ = ["payroll_db"]

pytestmark = pytest.mark.asyncio

RUN = "run-h-2026-09"
SRE = f"sre-{RUN}-emp-olle"


def scenario() -> dict[str, list[Row]]:
  # A monthly salary left on the employee from before the switch to timlön.
  olle = employee("emp-olle", first_name="Olle", salary_type="hourly", monthly_salary=30000, hourly_rate=200)
  return {
    "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN, 2026, 9, "2026-09-25")],
    "employees": [olle],
    "salary_run_employees": [roster_row(RUN, olle, monthly_salary=30000)],
    "salary_line_items": [line(SRE, "li-olle-base", "hourly_salary", "Timlön", 0)],
    "salary_absence_days": absence("emp-olle", [(day, "sick") for day in ("2026-09-14", "2026-09-15", "2026-09-16")]),
    "salary_worked_days": worked("emp-olle", [(day, 8) for day in ("2026-09-07", "2026-09-08", "2026-09-09", "2026-09-10", "2026-09-11")]),
  }


class TestRunSalaryCalculationHourlySickPay:
  async def test_adds_sjuklon_for_the_sick_hours_on_top_of_the_worked_hours_less_the_karensavdrag(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(scenario())
    result = await payroll_db.calculate(RUN)
    assert result.ok, result.details

    lines = await payroll_db.lines(SRE)
    assert [(li["quantity"], li["amount"]) for li in hourly_line(lines)] == [(40, 8000)]
    # 3 x 8 h x 200 x 0,8 = 3 840; karens 0,2 x 0,8 x 200 x 40 = 1 280. The stale 30 000 kr monthly salary deducts
    # nothing.
    assert [(li["quantity"], li["amount"]) for li in lines if li["item_type"] == "sick_day2_14"] == [(24, 3840)]
    assert [li["amount"] for li in lines if li["item_type"] == "sick_karens"] == [-1280]
    assert not [li for li in lines if li["item_type"] == "sick_day15_plus"]

    sre = await payroll_db.one("salary_run_employees", SRE)
    assert sre["gross_salary"] == 10560  # 8 000 + 3 840 - 1 280
    assert sre["sick_days"] == 3
    named = "Karensavdraget för timavlönade bygger på Timmar per vecka hos den anställde: Olle Testsson (40 tim/vecka)"
    assert any(named in warning for warning in result.warnings)

  async def test_refuses_the_run_by_name_when_a_sick_row_has_no_hours_and_writes_nothing(self, payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch) -> None:
    await payroll_db.seed(scenario())
    load = run_calculation.load_run_absence

    async def without_hours(*args: Any, **kwargs: Any) -> Any:
      """The table refuses a day of 0 hours, so the row loses them between the read and the pricing."""
      loaded = await load(*args, **kwargs)
      for rows in loaded.values():
        for day in rows.period_days:
          if day["absence_date"] == "2026-09-15":
            day["hours"] = 0
      return loaded

    monkeypatch.setattr(run_calculation, "load_run_absence", without_hours)
    result = await payroll_db.calculate(RUN)
    assert (result.ok, result.code) == (False, "VALIDATION_ERROR")
    assert isinstance(result.details, dict)
    assert result.details.keys() == {"issues", "reason"}
    assert result.details["reason"] == "absence_input_incomplete"
    [issue] = result.details["issues"]
    assert re.match(r"Olle Testsson: Sjukdagen 2026-09-15 saknar timmar", issue)
    assert [li["id"] for li in await payroll_db.lines(SRE)] == ["li-olle-base"]
    assert (await payroll_db.one("salary_run_employees", SRE))["gross_salary"] == 0
