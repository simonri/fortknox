"""Port of src/lib/salary/__tests__/run-calculation-procentregel-absence.test.ts (3 cases): semesterlönegrundande
frånvaro through the real calculation (#60 part C, Semesterlagen 16 b § andra och tredje stycket, 17-17 a §§).

- An hourly employee's sick days add the hours they would have worked at full timlön to the procentregeln base; the
  80 % sjuklön stays out.
- The VAB and parental 120-date cap counts within the intjänandeår, which follows the company's semesterår basis:
  1 April under the statutory basis, 1 January under the calendar one."""

from datetime import date, timedelta
from typing import Any, Literal

import pytest
from api.money import round_ore_double
from api.tests.salary.payroll_fixtures import PayrollDb, Row, absence, draft_run, employee, line, payroll_db, roster_row, worked

__all__ = ["payroll_db"]

pytestmark = pytest.mark.asyncio


def dates(start: str, count: int) -> list[str]:
  """Every calendar date from `start`, `count` of them."""
  return [(date.fromisoformat(start) + timedelta(days=i)).isoformat() for i in range(count)]


class TestRunSalaryCalculationProcentregelnBaseWithAbsence:
  async def test_puts_an_hourly_employees_sick_hours_at_full_timlon_in_the_base_not_the_sjuklon(self, payroll_db: PayrollDb) -> None:
    run = "run-p-2026-09"
    sre_id = f"sre-{run}-emp-olle"
    olle = employee("emp-olle", first_name="Olle", salary_type="hourly", monthly_salary=None, hourly_rate=200, vacation_rule="procentregeln")
    await payroll_db.seed(
      {
        "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}}],
        "salary_runs": [draft_run(run, 2026, 9, "2026-09-25")],
        "employees": [olle],
        "salary_run_employees": [roster_row(run, olle)],
        "salary_line_items": [line(sre_id, "li-olle-base", "hourly_salary", "Timlön", 0)],
        "salary_absence_days": absence("emp-olle", [(day, "sick") for day in dates("2026-09-14", 3)]),
        "salary_worked_days": worked("emp-olle", [(day, 8) for day in dates("2026-09-07", 5)]),
      }
    )
    result = await payroll_db.calculate(run)
    assert result.ok, result.details

    sre = await payroll_db.one("salary_run_employees", sre_id)
    # Paid: 8 000 worked + 3 840 sjuklön - 1 280 karens. Base: 8 000 + 24 h x 200 = 12 800, where it used to be
    # 8 000 + 3 840 = 11 840.
    assert sre["gross_salary"] == 10560
    assert sre["vacation_accrual"] == round_ore_double(12800 * 0.12)
    step = next(s for s in sre["calculation_breakdown"]["steps"] if s["label"] == "Semesterlönegrundande frånvaro (Semesterlagen 16 b §)")
    assert (step["input"]["hourly_rate"], step["input"]["hours"], step["output"]) == (200, 24, 4800)
    sjuklon = next(li for li in await payroll_db.lines(sre_id) if li["item_type"] == "sick_day2_14")
    assert (sjuklon["amount"], sjuklon["is_vacation_basis"]) == (3840, False)


class TestTheVabCapCountsWithinTheIntjanandearOfTheCompanysBasis:
  RUN = "run-p-2026-03"
  SRE = f"sre-{RUN}-emp-vera"

  async def calculate(self, db: PayrollDb, basis: Literal["calendar", "statutory_apr_mar"]) -> tuple[dict[str, Any], Any]:
    """120 VAB dates from 1 September to 29 December 2025, one more in March 2026: the VAB line and the accrual."""
    vera: Row = employee("emp-vera", first_name="Vera", monthly_salary=30000, vacation_rule="procentregeln")
    await db.seed(
      {
        "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}, "salary_vacation_year_basis": basis}],
        "salary_runs": [draft_run(self.RUN, 2026, 3, "2026-03-25")],
        "employees": [vera],
        "salary_run_employees": [roster_row(self.RUN, vera)],
        "salary_line_items": [line(self.SRE, "li-vera-base", "monthly_salary", "Grundlön", 30000)],
        "salary_absence_days": absence("emp-vera", [(day, "vab") for day in [*dates("2025-09-01", 120), "2026-03-10"]]),
      }
    )
    result = await db.calculate(self.RUN)
    assert result.ok, result.details
    vab = next(li for li in await db.lines(self.SRE) if li["item_type"] == "vab")
    return vab, (await db.one("salary_run_employees", self.SRE))["vacation_accrual"]

  async def test_calendar_basis_the_year_began_1_january_so_the_march_date_qualifies_and_the_base_stays_whole(self, payroll_db: PayrollDb) -> None:
    vab, accrual = await self.calculate(payroll_db, "calendar")
    assert (vab["description"], vab["is_vacation_basis"]) == ("VAB (1 dagar)", False)
    assert accrual == 3600

  async def test_statutory_basis_the_year_began_1_april_2025_so_the_march_date_is_date_121_and_lowers_the_base(self, payroll_db: PayrollDb) -> None:
    vab, accrual = await self.calculate(payroll_db, "statutory_apr_mar")
    assert (vab["description"], vab["is_vacation_basis"]) == ("VAB (1 dagar, ej semestergrundande)", True)
    assert accrual == round_ore_double((30000 - 1428.57) * 0.12)
