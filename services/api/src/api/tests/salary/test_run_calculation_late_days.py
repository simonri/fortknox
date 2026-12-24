"""Port of src/lib/salary/__tests__/run-calculation-late-days.test.ts (18 cases): late days in the calculation, register
days from an earlier, already paid or declared period, carried to a later run (carried_to_run_id, api.salary.late_days).

The case behind it: parental leave in October became known after the October run was paid. The days could not be
registered (the October window was locked), so the November pay carried a deduction typed in by hand and the November
AGI had no frånvarouppgifter for them, which belong in the period whose pay the absence reduces (Skatteverket, Teknisk
beskrivning 1.1.18.2, 5.6). Now the days are registered on their October dates and carried to November: November deducts
them like its own days and names them on the payslip, and no run reading October's window does."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from api.salary.run_calculation import RunSalaryCalculationResult
from api.tests.salary.payroll_fixtures import PayrollDb, Row, absence, draft_run, employee, hourly_line, line, new_payroll, payroll_db, roster_row, worked

__all__ = ["new_payroll", "payroll_db"]

pytestmark = pytest.mark.asyncio

type NewPayroll = Callable[[], Awaitable[PayrollDb]]

OCTOBER = "run-2026-10"
NOVEMBER = "run-2026-11"
OCTOBER_CORRECTION = "run-2026-10-correction"
NOVEMBER_CORRECTION = "run-2026-11-correction"

# Parental leave Monday 5 to Friday 23 October: 15 working days, registered late.
LATE_PARENTAL = [(f"2026-10-{day:02d}", "parental") for week in (5, 12, 19) for day in range(week, week + 5)]


def october(run_id: str = OCTOBER, **fields: Any) -> Row:
  return draft_run(run_id, 2026, 10, "2026-10-23", **{"deviation_period_start": "2026-10-01", "deviation_period_end": "2026-10-31", **fields})


def november(run_id: str = NOVEMBER, **fields: Any) -> Row:
  return draft_run(run_id, 2026, 11, "2026-11-25", **{"deviation_period_start": "2026-11-01", "deviation_period_end": "2026-11-30", **fields})


def corrected_november() -> list[Row]:
  return [november(status="corrected"), november(NOVEMBER_CORRECTION, is_correction=True, corrects_run_id=NOVEMBER)]


def corrected_october() -> list[Row]:
  return [october(status="corrected"), october(OCTOBER_CORRECTION, is_correction=True, corrects_run_id=OCTOBER), november()]


def carried(rows: list[Row], run_id: str) -> list[Row]:
  return [{**row, "carried_to_run_id": run_id} for row in rows]


def anna_days(*rows: tuple[Any, ...]) -> list[Row]:
  return absence("emp-anna", rows)


def late_parental(run_id: str = NOVEMBER) -> list[Row]:
  return carried(anna_days(*LATE_PARENTAL), run_id)


def tim(**overrides: Any) -> Row:
  return employee("emp-tim", first_name="Tim", salary_type="hourly", monthly_salary=None, hourly_rate=200, **overrides)


@dataclass
class Scenario:
  """A company with a booked October (window October) and a November draft (window November), unless `runs` says
  otherwise, and one employee on the run to calculate."""

  seed: dict[str, list[Row]]
  run_id: str
  sre_id: str


def scenario(
  *,
  emp: Row | None = None,
  absences: list[Row] | None = None,
  worked_days: list[Row] | None = None,
  runs: list[Row] | None = None,
  calculate: str = NOVEMBER,
  policy: dict[str, Any] | None = None,
) -> Scenario:
  emp = emp or employee("emp-anna", first_name="Anna", monthly_salary=42000)
  sre = roster_row(calculate, emp)
  base = ("hourly_salary", "Timlön", 0) if emp["salary_type"] == "hourly" else ("monthly_salary", "Grundlön", emp["monthly_salary"])
  return Scenario(
    seed={
      "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": policy or {}}],
      "salary_runs": runs or [october(status="booked"), november()],
      "employees": [emp],
      "salary_run_employees": [sre],
      "salary_line_items": [line(sre["id"], "li-base", *base)],
      "salary_absence_days": absences or [],
      "salary_worked_days": worked_days or [],
    },
    run_id=calculate,
    sre_id=sre["id"],
  )


@dataclass
class Calculated:
  result: RunSalaryCalculationResult
  sre: Row
  # The payslip without its Grundlön line.
  lines: list[Row]

  @property
  def issue(self) -> str:
    assert (self.result.ok, self.result.code) == (False, "VALIDATION_ERROR")
    assert isinstance(self.result.details, dict)
    return self.result.details["issues"][0]

  @property
  def reason(self) -> Any:
    assert isinstance(self.result.details, dict)
    return self.result.details["reason"]

  def warned(self, words: str) -> bool:
    return any(words in warning for warning in self.result.warnings)


async def calculate(db: PayrollDb, s: Scenario) -> Calculated:
  await db.seed(s.seed)
  result = await db.calculate(s.run_id)
  lines = [
    {column: li[column] for column in ("item_type", "description", "quantity", "amount")}
    for li in await db.lines(s.sre_id)
    if li["item_type"] != "monthly_salary"
  ]
  return Calculated(result=result, sre=await db.one("salary_run_employees", s.sre_id), lines=lines)


class TestRunSalaryCalculationLateDaysCarriedToTheRun:
  async def test_deducts_octobers_late_parental_leave_in_november_like_novembers_own_days_and_names_the_dates(self, payroll_db: PayrollDb) -> None:
    c = await calculate(payroll_db, scenario(absences=late_parental()))
    assert c.result.ok, c.result.details
    # 15 days x 42 000 / 21 (2 000 kr a day) = 30 000 kr.
    assert c.lines == [
      {
        "item_type": "parental_leave",
        "description": "Föräldraledighet (15 dagar), från tidigare period: 2026-10-05 till 2026-10-23",
        "quantity": 15,
        "amount": -30000,
      }
    ]
    assert (c.sre["gross_salary"], c.sre["parental_days"]) == (12000, 15)

  async def test_deducts_the_same_amount_as_the_runs_own_days_would(self, payroll_db: PayrollDb, new_payroll: NewPayroll) -> None:
    # The same 15 days, had they been in the run's own window.
    timely_run = november(deviation_period_start="2026-10-01", deviation_period_end="2026-10-31")
    timely = await calculate(payroll_db, scenario(absences=anna_days(*LATE_PARENTAL), runs=[timely_run]))
    late = await calculate(await new_payroll(), scenario(absences=late_parental()))
    assert timely.result.ok and late.result.ok
    for column in ("gross_salary", "tax_withheld", "net_salary"):
      assert late.sre[column] == timely.sre[column]
    assert [li["amount"] for li in late.lines] == [li["amount"] for li in timely.lines]

  async def test_adds_late_days_to_the_windows_own_days_saying_which_came_from_the_earlier_period(self, payroll_db: PayrollDb) -> None:
    late = carried(anna_days(("2026-10-29", "parental"), ("2026-10-30", "parental")), NOVEMBER)
    c = await calculate(payroll_db, scenario(absences=[*late, *anna_days(("2026-11-02", "parental"))]))
    assert c.lines == [
      {
        "item_type": "parental_leave",
        "description": "Föräldraledighet (3 dagar), varav från tidigare period: 2026-10-29 till 2026-10-30",
        "quantity": 3,
        "amount": -6000,
      }
    ]

  async def test_never_deducts_a_late_day_in_a_run_whose_window_holds_its_date(self, payroll_db: PayrollDb) -> None:
    """October corrected: its correction draft re-reads October's window and leaves the days to November."""
    c = await calculate(payroll_db, scenario(calculate=OCTOBER_CORRECTION, absences=late_parental(), runs=corrected_october()))
    assert c.result.ok, c.result.details
    assert c.lines == []
    assert c.sre["gross_salary"] == 42000

  async def test_warns_that_late_days_in_a_correction_must_replace_a_deduction_typed_by_hand_into_the_paid_run(
    self, payroll_db: PayrollDb, new_payroll: NewPayroll
  ) -> None:
    s = scenario(calculate=NOVEMBER_CORRECTION, absences=late_parental(NOVEMBER_CORRECTION), runs=corrected_november())
    c = await calculate(payroll_db, s)
    assert c.result.ok, c.result.details
    assert c.warned("dras här i en rättelse av en utbetald körning")

    ordinary = await calculate(await new_payroll(), scenario(absences=late_parental()))
    assert ordinary.result.ok
    assert not ordinary.warned("rättelse")

  async def test_names_the_hand_typed_deduction_a_correction_copied_from_the_paid_run_while_late_days_sit_beside_it(
    self, payroll_db: PayrollDb, new_payroll: NewPayroll
  ) -> None:
    def correction() -> Scenario:
      return scenario(calculate=NOVEMBER_CORRECTION, absences=late_parental(NOVEMBER_CORRECTION), runs=corrected_november())

    s = correction()
    s.seed["salary_line_items"].append(line(s.sre_id, "li-hand", "gross_deduction_other", "Löneavdrag föräldraledighet oktober", -30000))
    c = await calculate(payroll_db, s)
    assert c.result.ok, c.result.details
    assert c.warned('Anna Testsson ("Löneavdrag föräldraledighet oktober")')
    # Both still deduct: the warning is what stops the double deduction.
    assert sorted(li["item_type"] for li in c.lines if li["amount"] == -30000) == ["gross_deduction_other", "parental_leave"]

    # Removed, the warning goes.
    clean = await calculate(await new_payroll(), correction())
    assert clean.result.ok
    assert not clean.warned("handskrivna avdragsraden")

  async def test_a_correction_of_november_still_deducts_the_days_carried_to_the_run_it_corrects(self, payroll_db: PayrollDb) -> None:
    c = await calculate(payroll_db, scenario(calculate=NOVEMBER_CORRECTION, absences=late_parental(), runs=corrected_november()))
    assert c.result.ok, c.result.details
    assert [(li["item_type"], li["amount"]) for li in c.lines] == [("parental_leave", -30000)]

  async def test_continues_a_sjukloneperiod_an_earlier_run_priced_with_no_second_karens(self, payroll_db: PayrollDb) -> None:
    # Tuesday and Wednesday, paid in October with the karensavdrag; Thursday, known late, is a day 2-14 day.
    paid = anna_days(("2026-10-13", "sick"), ("2026-10-14", "sick"))
    c = await calculate(payroll_db, scenario(absences=[*paid, *carried(anna_days(("2026-10-15", "sick")), NOVEMBER)]))
    assert c.result.ok, c.result.details
    assert c.lines == [
      {
        "item_type": "sick_day2_14",
        "description": "Sjuklön dag 1-14 (1 dagar), från tidigare period: 2026-10-15",
        "quantity": 1,
        # 20 % of a day's pay: the employer pays 80 % of it as sjuklön.
        "amount": -400,
      }
    ]

  async def test_refuses_a_late_sick_day_placed_before_sick_days_an_earlier_run_already_priced_in_the_same_period(self, payroll_db: PayrollDb) -> None:
    paid = anna_days(("2026-10-14", "sick"), ("2026-10-15", "sick"))
    c = await calculate(payroll_db, scenario(absences=[*paid, *carried(anna_days(("2026-10-13", "sick")), NOVEMBER)]))
    assert "Sjukdagen 2026-10-13" in c.issue
    assert "2026-10-14" in c.issue
    assert c.reason == "absence_input_incomplete"
    # Nothing was written.
    assert c.lines == []

  async def test_refuses_late_long_leave_under_the_calendar_day_convention_naming_the_days(self, payroll_db: PayrollDb) -> None:
    c = await calculate(payroll_db, scenario(policy={"long_leave": "calendar_after_five_workdays"}, absences=late_parental()))
    assert "2026-10-05 till 2026-10-23" in c.issue

  async def test_pays_late_hours_on_top_of_the_periods_own_and_keeps_them_out_of_its_hours_worked(self, payroll_db: PayrollDb) -> None:
    late = carried(worked("emp-tim", [("2026-10-28", 8), ("2026-10-29", 8), ("2026-10-30", 8)]), NOVEMBER)
    own = worked("emp-tim", [("2026-11-02", 8), ("2026-11-03", 8)])
    c = await calculate(payroll_db, scenario(emp=tim(), worked_days=[*late, *own]))
    assert c.result.ok, c.result.details
    assert hourly_line(c.lines) == [
      {
        "item_type": "hourly_salary",
        "description": "Timlön, varav från tidigare period: 2026-10-28 till 2026-10-30",
        "quantity": 40,
        "amount": 8000,
      }
    ]
    assert c.sre["gross_salary"] == 8000
    # The period's own hours: the late ones belong to October.
    assert c.sre["hours_worked"] == 16

  async def test_adds_late_hours_to_a_period_kept_as_one_total_on_the_run_row(self, payroll_db: PayrollDb) -> None:
    s = scenario(emp=tim(), worked_days=carried(worked("emp-tim", [("2026-10-30", 8)]), NOVEMBER))
    s.seed["salary_run_employees"][0]["hours_worked"] = 10
    c = await calculate(payroll_db, s)
    assert c.result.ok, c.result.details
    assert (c.sre["gross_salary"], c.sre["hours_worked"]) == (3600, 10)

  async def test_says_the_late_days_are_priced_with_this_runs_pay_and_names_the_employee(self, payroll_db: PayrollDb, new_payroll: NewPayroll) -> None:
    c = await calculate(payroll_db, scenario(absences=late_parental()))
    assert c.result.ok, c.result.details
    assert c.warned("Dagar från en tidigare period räknas med den här körningens lön, lönetyp, sysselsättningsgrad och schema: Anna")

    timely = await calculate(await new_payroll(), scenario(absences=anna_days(("2026-11-02", "parental"))))
    assert timely.result.ok
    assert not timely.warned("tidigare period")

  async def test_a_karensavdrag_line_names_its_own_periods_first_day_and_never_the_late_dates_of_another(self, payroll_db: PayrollDb) -> None:
    # An isolated late sick day, Tuesday 20 October, and November's own, Tuesday and Wednesday.
    late = carried(anna_days(("2026-10-20", "sick")), NOVEMBER)
    c = await calculate(payroll_db, scenario(absences=[*late, *anna_days(("2026-11-03", "sick"), ("2026-11-04", "sick"))]))
    assert c.result.ok, c.result.details
    described = {kind: [li["description"] for li in c.lines if li["item_type"] == kind] for kind in ("sick_karens", "sick_day2_14")}
    assert described["sick_karens"] == ["Karensavdrag (2026-10-20)", "Karensavdrag (2026-11-03)"]
    assert described["sick_day2_14"] == ["Sjuklön dag 1-14 (3 dagar), varav från tidigare period: 2026-10-20"]

  async def test_refuses_a_late_vab_day_of_an_hourly_employee(self, payroll_db: PayrollDb) -> None:
    """No pay of this run is reduced by it."""
    c = await calculate(payroll_db, scenario(emp=tim(), absences=carried(absence("emp-tim", [("2026-10-20", "vab")]), NOVEMBER)))
    assert "2026-10-20" in c.issue
    assert "timlön" in c.issue
    assert c.reason == "absence_input_incomplete"

  async def test_refuses_late_parental_leave_when_this_run_pays_no_monthly_salary(self, payroll_db: PayrollDb) -> None:
    s = scenario(absences=late_parental())
    s.seed["salary_run_employees"][0]["monthly_salary"] = 0
    c = await calculate(payroll_db, s)
    assert "månadslönen är 0 kr" in c.issue

  async def test_refuses_a_run_whose_late_days_belong_to_an_employee_no_longer_on_it_naming_them_and_the_days(self, payroll_db: PayrollDb) -> None:
    s = scenario(absences=carried(absence("emp-bo", [("2026-10-20", "vab")]), NOVEMBER), worked_days=carried(worked("emp-bo", [("2026-10-21", 8)]), NOVEMBER))
    s.seed["employees"].append(employee("emp-bo", first_name="Bo", last_name="Berg"))
    c = await calculate(payroll_db, s)
    assert "Bo Berg" in c.issue
    assert "2026-10-20 till 2026-10-21" in c.issue
    assert c.reason == "late_days_without_payslip"
    # Nothing was written.
    assert c.lines == []

  async def test_a_day_carried_to_another_run_is_not_one_of_this_windows_days(self, payroll_db: PayrollDb) -> None:
    # October's correction draft again, now with an hourly employee whose late October hours went to November.
    worked_days = [*worked("emp-tim", [("2026-10-05", 8)]), *carried(worked("emp-tim", [("2026-10-30", 8)]), NOVEMBER)]
    c = await calculate(payroll_db, scenario(emp=tim(), calculate=OCTOBER_CORRECTION, worked_days=worked_days, runs=corrected_october()))
    assert c.result.ok, c.result.details
    assert (c.sre["gross_salary"], c.sre["hours_worked"]) == (1600, 8)
