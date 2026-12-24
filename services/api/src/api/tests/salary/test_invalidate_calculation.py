"""Port of src/lib/salary/__tests__/invalidate-calculation.test.ts (17 cases). One rule behind every door: a write that
changes an input the engine reads leaves the run stale, so approval and booking refuse figures the engine did not
produce for the current inputs (api.salary.calculation_state).

The TS ran the doors on an in-memory table double; here they run on real rows. The case the rule exists for: a
10 000 kr bonus added after the calculation that the voucher never pays, 7210 staying at 40 000."""

import re
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import LedgerOperationContext
from api.salary import (
  absence,
  employee_benefits,
  employee_commands,
  employee_recurring_lines,
  expense_claim_lines,
  opening_balances,
  payslip_lines,
  run_employees,
  shift_premium_rules,
  update_run,
  worked_days,
)
from api.salary.calculation_state import roster_rows_without_calculation, run_calculation_state
from api.salary.invalidate_calculation import changes_calculation_input
from api.salary.rows import update_returning
from api.salary.run_status_recall import revert_salary_run_to_draft
from api.salary.salary_entries import build_salary_run_entry_lines, salary_run_data_from_rows
from api.tests.salary.conftest import insert_row, refuse
from api.tests.salary.payroll_fixtures import PayrollDb, Row, benefit, draft_run, employee, line, payroll_db, premium_rule, recurring, roster_row

__all__ = ["payroll_db"]

RUN = "run-sep"
APPROVED = "run-aug"
CALCULATED = {"steps": [{"label": "Bruttolön", "formula": "", "input": {}, "output": 40000}]}
BONUS = {"item_type": "bonus", "description": "Bonus", "amount": 10000, "sort_order": 0}
RULE_INPUT = {
  "name": "OB kväll",
  "day_of_week": [1, 2, 3, 4, 5],
  "start_time": "18:00",
  "end_time": "22:00",
  "amount_form": "percent_of_hourly",
  "premium_percent": 50,
  "valid_from": "2026-01-01",
  "item_type": "ob_weekday_evening",
  "priority": 1,
  "applies_to_all_employees": True,
  "applies_to_employee_ids": [],
  "is_active": True,
}


class Payroll:
  """The seeded company, its rows by the names the fixture gave them."""

  def __init__(self, db: PayrollDb) -> None:
    self.db = db
    self.session = db.session
    self.anna: dict[str, Any] = {"company_id": db.company_id, "employee_id": db.id_of("anna")}
    self.run: dict[str, Any] = {"company_id": db.company_id, "salary_run_id": db.id_of(RUN)}
    self.user: dict[str, Any] = {"user_id": db.user.id}

  async def edit(self, table: str, name: str, values: Row) -> None:
    updated = await update_returning(self.session, table, values, {"id": self.db.id_of(name)}, returning="id")
    assert updated.error is None and len(updated.rows) == 1, updated.error

  async def roster(self, run_id: str) -> list[Row]:
    return [row for row in await self.db.rows("salary_run_employees") if row["salary_run_id"] == run_id]

  async def state(self, run_id: str = RUN) -> str:
    return run_calculation_state(await self.db.one("salary_runs", run_id), await self.roster(run_id))

  async def stale(self, run_id: str = RUN) -> list[str]:
    return sorted(row["employee_id"] for row in roster_rows_without_calculation(await self.roster(run_id)))

  async def add_bonus(self, **options: Any) -> dict[str, Any]:
    return await payslip_lines.create_payslip_line(self.session, **self.run, target={"employeeId": self.db.id_of("anna")}, body=dict(BONUS), **options)

  async def update_anna(self, **patch: Any) -> dict[str, Any]:
    result = await employee_commands.update_employee(self.session, **self.anna, patch=patch)
    assert result["ok"], result
    return result

  async def register_absence(self, day: str) -> None:
    result = await absence.upsert_absence_day(self.session, **self.anna, day={"absence_date": day, "absence_type": "sick", "hours": 8})
    assert result["ok"], result

  async def register_hours(self, day: str, **options: Any) -> None:
    result = await worked_days.upsert_worked_days(self.session, **self.anna, days=[{"work_date": day, "hours": 8}], **options)
    assert result["ok"], result


@pytest_asyncio.fixture
async def payroll(payroll_db: PayrollDb) -> Payroll:
  """September, a calculated draft with Anna and Bo; August, approved, with Anna; Cia on no run."""
  anna, bo = employee("anna", monthly_salary=40000), employee("bo", monthly_salary=30000)

  def calculated(run_id: str, emp: Row) -> Row:
    return roster_row(run_id, emp, calculation_breakdown=CALCULATED, gross_salary=emp["monthly_salary"])

  on_run = calculated(RUN, anna)
  await payroll_db.seed(
    {
      "employees": [anna, bo, employee("cia")],
      "salary_runs": [
        draft_run(RUN, 2026, 9, "2026-09-25", calculation_params={}),
        draft_run(APPROVED, 2026, 8, "2026-08-25", calculation_params={}, status="approved"),
      ],
      "salary_run_employees": [on_run, calculated(RUN, bo), calculated(APPROVED, anna)],
      "salary_line_items": [line(on_run["id"], "base", "monthly_salary", "Grundlön", 40000), line(on_run["id"], "li-bonus", "bonus", "Bonus", 1000)],
      "employee_benefits": [benefit("benefit-1", "anna", "other", "Parkering", 500)],
      "employee_recurring_lines": [recurring("recurring-1", "anna", "gross_deduction_other", "Cykel", -500)],
      "shift_premium_rules": [
        premium_rule(
          "rule-1", "OB kväll", [1, 2, 3, 4, 5], "18:00", "22:00", 50, "ob_weekday_evening", 1, amount_form="percent_of_hourly", valid_from="2026-01-01"
        )
      ],
    }
  )
  await insert_row(
    payroll_db.session,
    "expense_claims",
    {
      "company_id": payroll_db.company_id,
      "user_id": payroll_db.user.id,
      "employee_id": payroll_db.id_of("anna"),
      "claimant_name": "Anna",
      "status": "registered",
      "description": "Tåg",
      "expense_date": date(2026, 9, 2),
      "amount_sek": 420,
      "expense_account": "5800",
      "liability_account": "2820",
    },
  )
  return Payroll(payroll_db)


type Door = Callable[[Payroll], Awaitable[dict[str, Any]]]

ANNA_ONLY = ["anna"]
EVERYONE = ["anna", "bo"]
SICK_DAY = {"absence_date": "2026-09-07", "absence_type": "sick", "hours": 8}
SEVENTH_TO_EIGHTH = {"from_": "2026-09-07", "to": "2026-09-08"}
WORKED_DAY = {"work_date": "2026-09-07", "hours": 8}
BENEFIT_INPUT = {"benefit_type": "other", "description": "Parkering", "monthly_value": 500, "valid_from": "2026-01-01"}
RECURRING_INPUT = {"item_type": "gross_deduction_other", "description": "Cykel", "amount": -500, "valid_from": "2026-01-01"}
OPENING_BALANCES = {
  "cutover_date": "2026-01-01",
  "ytd_gross": 0,
  "ytd_tax": 0,
  "ytd_net": 0,
  "vacation_paid_days_remaining": 0,
  "vacation_days_taken_this_year": 0,
  "vacation_saved_days_by_year": {},
  "opening_semester_liability": 0,
  "opening_semester_liability_avgifter": 0,
  "karens_periods_adjustment": 2,
}

# Every write to an input the engine reads, by door module.
DOORS: list[tuple[str, Door, list[str]]] = [
  ("create_payslip_line", lambda p: p.add_bonus(), ANNA_ONLY),
  (
    "update_payslip_line",
    lambda p: payslip_lines.update_payslip_line(p.session, **p.run, line_id=p.db.id_of("li-bonus"), patch={"amount": 12000}),
    ANNA_ONLY,
  ),
  ("delete_payslip_line", lambda p: payslip_lines.delete_payslip_line(p.session, **p.run, line_id=p.db.id_of("li-bonus")), ANNA_ONLY),
  (
    "add_open_expense_claims_to_payslip",
    lambda p: expense_claim_lines.add_open_expense_claims_to_payslip(p.session, **p.run, employee_id=p.db.id_of("anna")),
    ANNA_ONLY,
  ),
  (
    "set_run_employee_salary",
    lambda p: run_employees.set_run_employee_salary(p.session, **p.run, employee_id=p.db.id_of("anna"), monthly_salary=41000),
    ANNA_ONLY,
  ),
  ("update_draft_salary_run", lambda p: update_run.update_draft_salary_run(p.session, **p.run, patch={"payment_date": "2026-09-26"}), EVERYONE),
  ("remove_employee_from_run", lambda p: run_employees.remove_employee_from_run(p.session, **p.run, employee_id=p.db.id_of("bo")), ANNA_ONLY),
  ("upsert_absence_day", lambda p: absence.upsert_absence_day(p.session, **p.anna, day=SICK_DAY), ANNA_ONLY),
  (
    "upsert_absence_range",
    lambda p: absence.upsert_absence_range(p.session, **p.anna, **SEVENTH_TO_EIGHTH, absence_type="sick", hours_per_day=8),
    ANNA_ONLY,
  ),
  ("delete_absence_range", lambda p: absence.delete_absence_range(p.session, **p.anna, **SEVENTH_TO_EIGHTH), ANNA_ONLY),
  ("replace_worked_day", lambda p: worked_days.replace_worked_day(p.session, **p.anna, day=WORKED_DAY), ANNA_ONLY),
  ("upsert_worked_days", lambda p: worked_days.upsert_worked_days(p.session, **p.anna, days=[WORKED_DAY]), ANNA_ONLY),
  ("delete_worked_days_range", lambda p: worked_days.delete_worked_days_range(p.session, **p.anna, **SEVENTH_TO_EIGHTH), ANNA_ONLY),
  ("create_employee_benefit", lambda p: employee_benefits.create_employee_benefit(p.session, **p.anna, **p.user, body=dict(BENEFIT_INPUT)), ANNA_ONLY),
  (
    "update_employee_benefit",
    lambda p: employee_benefits.update_employee_benefit(p.session, **p.anna, benefit_id=p.db.id_of("benefit-1"), patch={"monthly_value": 700}),
    ANNA_ONLY,
  ),
  ("delete_employee_benefit", lambda p: employee_benefits.delete_employee_benefit(p.session, **p.anna, benefit_id=p.db.id_of("benefit-1")), ANNA_ONLY),
  (
    "create_employee_recurring_line",
    lambda p: employee_recurring_lines.create_employee_recurring_line(p.session, **p.anna, **p.user, body=dict(RECURRING_INPUT)),
    ANNA_ONLY,
  ),
  (
    "update_employee_recurring_line",
    lambda p: employee_recurring_lines.update_employee_recurring_line(p.session, **p.anna, line_id=p.db.id_of("recurring-1"), patch={"amount": -700}),
    ANNA_ONLY,
  ),
  (
    "delete_employee_recurring_line",
    lambda p: employee_recurring_lines.delete_employee_recurring_line(p.session, **p.anna, line_id=p.db.id_of("recurring-1")),
    ANNA_ONLY,
  ),
  ("update_employee_the_tax_table", lambda p: p.update_anna(tax_table_number=34), ANNA_ONLY),
  ("update_employee_f_skatt", lambda p: p.update_anna(f_skatt_status="f_skatt"), ANNA_ONLY),
  ("update_employee_the_vacation_rule", lambda p: p.update_anna(vacation_rule="sammaloneregeln"), ANNA_ONLY),
  ("update_employee_the_salary", lambda p: p.update_anna(monthly_salary=41000), ANNA_ONLY),
  (
    "set_opening_balances_bulk",
    lambda p: opening_balances.set_opening_balances_bulk(
      p.session, company_id=p.db.company_id, **p.user, items=[{"employee_id": p.db.id_of("anna"), **OPENING_BALANCES}]
    ),
    ANNA_ONLY,
  ),
  (
    "create_shift_premium_rule",
    lambda p: shift_premium_rules.create_shift_premium_rule(p.session, company_id=p.db.company_id, **p.user, input_=RULE_INPUT),
    EVERYONE,
  ),
  (
    "update_shift_premium_rule",
    lambda p: shift_premium_rules.update_shift_premium_rule(p.session, company_id=p.db.company_id, rule_id=p.db.id_of("rule-1"), input_={"name": "OB natt"}),
    EVERYONE,
  ),
  (
    "delete_shift_premium_rule",
    lambda p: shift_premium_rules.delete_shift_premium_rule(p.session, company_id=p.db.company_id, rule_id=p.db.id_of("rule-1")),
    EVERYONE,
  ),
]


@pytest.mark.asyncio
class TestEveryWriteToAnEngineInputLeavesTheRunStale:
  @pytest.mark.parametrize(("write", "expected"), [door[1:] for door in DOORS], ids=[door[0] for door in DOORS])
  async def test_door(self, payroll: Payroll, write: Door, expected: list[str]) -> None:
    assert await payroll.state() == "current"
    result = await write(payroll)
    assert result["ok"], result
    assert await payroll.state() == "stale"
    assert await payroll.stale() == expected
    # An approved run keeps what it was calculated with.
    assert await payroll.state(APPROVED) == "current"
    assert await payroll.stale(APPROVED) == []


@pytest_asyncio.fixture
async def one_employee(payroll_db: PayrollDb) -> Payroll:
  """One employee on a draft the engine can really calculate."""
  emp = employee("anna", monthly_salary=40000)
  sre = roster_row(RUN, emp)
  await payroll_db.seed(
    {
      "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}, "salary_vacation_year_basis": "calendar"}],
      "employees": [emp],
      "salary_runs": [draft_run(RUN, 2026, 9, "2026-09-25", voucher_series="A")],
      "salary_run_employees": [sre],
      "salary_line_items": [line(sre["id"], "base", "monthly_salary", "Grundlön", 40000)],
    }
  )
  return Payroll(payroll_db)


@pytest.mark.asyncio
class TestTheLineDoorEndToEnd:
  async def test_a_bonus_added_after_the_calculation_is_refused_its_old_voucher(self, one_employee: Payroll) -> None:
    """Only a recalculation makes the run current."""
    p = one_employee
    assert (await p.db.calculate(RUN)).ok
    assert await p.state() == "current"

    assert (await p.add_bonus())["ok"]
    assert await p.state() == "stale"

    assert (await p.db.calculate(RUN)).ok
    assert await p.state() == "current"
    [row] = await p.roster(RUN)
    assert row["gross_salary"] == 50000
    pay = {"employment_type": "employee", "personnel_category": "tjansteman", "default_dimensions": None, "f_skatt_status": "a_skatt"}
    run = salary_run_data_from_rows(await p.db.one("salary_runs", RUN), [{**row, "line_items": await p.db.rows("salary_line_items"), "employee": pay}])
    booked = build_salary_run_entry_lines(run, "Lön", "1930")
    assert [entry["debit_amount"] for entry in booked["salaryLines"] if entry["account_number"] == "7210"] == [50000]


@pytest.mark.asyncio
class TestWhatDoesNotTouchTheCalculation:
  async def test_a_dry_run_leaves_the_run_current(self, payroll: Payroll) -> None:
    p = payroll
    bonus = {**p.run, "line_id": p.db.id_of("li-bonus")}
    for result in (
      await p.add_bonus(dry_run=True),
      await payslip_lines.update_payslip_line(p.session, **bonus, patch={"amount": 12000}, dry_run=True),
      await payslip_lines.delete_payslip_line(p.session, **bonus, dry_run=True),
      await absence.upsert_absence_range(p.session, **p.anna, **SEVENTH_TO_EIGHTH, absence_type="sick", dry_run=True),
      await worked_days.upsert_worked_days(p.session, **p.anna, days=[WORKED_DAY], dry_run=True),
      await employee_commands.update_employee(p.session, **p.anna, patch={"tax_table_number": 34}, dry_run=True),
    ):
      assert result["ok"], result
    assert await p.state() == "current"

  async def test_an_employee_field_the_engine_does_not_read_leaves_the_run_current(self, payroll: Payroll) -> None:
    await payroll.update_anna(email="ny@example.se", clearing_number="6789", bank_account_number="123456789")
    assert await payroll.state() == "current"

  async def test_an_employee_field_saved_unchanged_leaves_the_run_current(self, payroll: Payroll) -> None:
    await payroll.update_anna(tax_table_number=33, hours_per_week=40)
    assert await payroll.state() == "current"

  async def test_hours_registered_after_the_window_leave_the_run_current(self, payroll: Payroll) -> None:
    """A timesheet filled in daily does not undo it."""
    await payroll.register_hours("2026-10-01")
    assert await payroll.state() == "current"

  async def test_a_sick_day_before_the_window_reaches_the_run_the_sjukloneperiod_looks_back(self, payroll: Payroll) -> None:
    await payroll.register_absence("2026-07-30")
    assert await payroll.state() == "stale"

  async def test_an_absence_after_the_window_leaves_the_run_current(self, payroll: Payroll) -> None:
    """Next month's sick days are next month's."""
    await payroll.register_absence("2026-10-02")
    assert await payroll.state() == "current"

  async def test_the_convention_that_measures_an_episode_past_the_window_reads_the_month_after_it_and_no_further(self, payroll: Payroll) -> None:
    policy = {"long_leave": "calendar_after_five_workdays", "leave_context": "all_registered"}
    await payroll.edit("salary_runs", RUN, {"calculation_params": {"salary_calculation_policy": policy}})
    await payroll.register_absence("2026-11-02")
    assert await payroll.state() == "current"
    await payroll.register_absence("2026-10-02")
    assert await payroll.state() == "stale"

  async def test_late_hours_carried_to_the_run_reach_it_though_its_window_does_not_hold_their_date(self, payroll: Payroll) -> None:
    # August is paid out: a day it never had is a late day, paid in September.
    await payroll.edit("salary_runs", APPROVED, {"status": "booked"})
    await payroll.register_hours("2026-08-20", carried_to_run_id=payroll.db.id_of(RUN))
    [day] = await payroll.db.rows("salary_worked_days")
    assert (day["work_date"], day["carried_to_run_id"]) == ("2026-08-20", RUN)
    assert await payroll.stale() == ["anna"]

  async def test_a_window_of_the_previous_month_is_read_as_stored(self, payroll: Payroll) -> None:
    await payroll.edit("salary_runs", APPROVED, {"deviation_period_start": "2026-06-01", "deviation_period_end": "2026-06-30"})
    await payroll.edit("salary_runs", RUN, {"deviation_period_start": "2026-07-01", "deviation_period_end": "2026-07-31"})
    await payroll.register_hours("2026-09-07")
    assert await payroll.state() == "current"
    await payroll.register_hours("2026-07-31")
    assert await payroll.state() == "stale"


@pytest.mark.asyncio
class TestARunInReview:
  async def test_goes_stale_when_an_employee_input_changes(self, payroll: Payroll) -> None:
    await payroll.edit("salary_runs", RUN, {"status": "review"})
    await payroll.update_anna(tax_table_number=34)
    assert await payroll.state() == "stale"

  async def test_the_way_back_runs_through_draft(self, one_employee: Payroll) -> None:
    """Review refuses the calculation; a revert and a calculation make the run current."""
    p = one_employee
    assert (await p.db.calculate(RUN)).ok
    await p.edit("salary_runs", RUN, {"status": "review"})
    await p.update_anna(tax_table_number=34)
    assert await p.state() == "stale"

    refused = await p.db.calculate(RUN)
    assert (refused.ok, refused.code) == (False, "SALARY_RUN_CALCULATE_FAILED")
    assert refused.details == {"currentStatus": "review", "reason": "not_draft"}

    ctx = LedgerOperationContext(session=p.session, company_id=p.db.company_id, log=structlog.get_logger(), user_id=p.db.user.id)
    assert (await revert_salary_run_to_draft(ctx, p.db.id_of(RUN))).ok
    assert (await p.db.calculate(RUN)).ok
    assert await p.state() == "current"


@pytest.mark.asyncio
class TestTheInvalidationFails:
  async def test_writes_nothing(self, payroll: Payroll) -> None:
    """A run must never read current over an input it did not see."""
    await refuse(payroll.session, "salary_run_employees", "BEFORE UPDATE")
    before = len(await payroll.db.rows("salary_line_items"))
    result = await payroll.add_bonus()
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")
    assert len(await payroll.db.rows("salary_line_items")) == before


@pytest.mark.asyncio
class TestAddingAnEmployee:
  async def test_arrives_without_a_calculation_as_it_always_has(self, payroll: Payroll) -> None:
    result = await run_employees.add_employee_to_run(payroll.session, **payroll.run, employee_id=payroll.db.id_of("cia"))
    assert result["ok"], result
    assert await payroll.state() == "stale"
    assert await payroll.stale() == ["cia"]


API = Path(run_employees.__file__).parents[1]
INPUT_TABLES = (
  "salary_line_items|salary_absence_days|salary_worked_days|employee_benefits|employee_recurring_lines|employee_opening_balances|shift_premium_rules"
)
# Writers that hold no calculated row. A new file is a door until it says otherwise.
NOT_A_DOOR = {
  "salary/run_calculation.py",  # the calculation itself
  "salary/create_run.py",  # a new run: nothing calculated yet
  "salary/correct_run.py",  # a new correction run: its breakdowns stay behind
  "salary/base_salary_line.py",  # through set_run_employee_salary and the calculation
  # Doors in Accounted at f55bc8614, still at the previous pin here: purchasing.delta.08 and .09 bring the step
  # (docs/port/FOLLOWUPS.md) and take these two out.
  "expenses/claims_service.py",
  "expenses/mileage_service.py",
}


class TestTheInputsReadFromTheCode:
  def test_every_file_that_writes_an_input_table_takes_the_step(self) -> None:
    sql = re.compile(rf"\b(?:INSERT INTO|UPDATE|DELETE FROM)\s+(?:{INPUT_TABLES})\b")
    helper = re.compile(rf"_returning\(\s*[\w.]+,\s*(?:\"(?:{INPUT_TABLES})\"|_TABLE\b)")
    table = re.compile(rf"^_TABLE = \"(?:{INPUT_TABLES})\"", re.MULTILINE)
    doors: dict[str, str] = {}
    for file in API.rglob("*.py"):
      name = file.relative_to(API).as_posix()
      if name.startswith("tests/"):
        continue
      source = file.read_text()
      if sql.search(source) or any('"' in match[0] or table.search(source) for match in helper.finditer(source)):
        doors[name] = source
    assert len(doors) > 5
    steps = ("invalidate_run_calculation(", "clear_worked_days_calculation(")
    assert {name for name, source in doors.items() if name not in NOT_A_DOOR and not any(step in source for step in steps)} == set()

  def test_every_employee_column_the_calculation_reads_invalidates_it(self) -> None:
    source = (API / "salary/run_calculation.py").read_text()
    read = set(re.findall(r"\bemp(?:\[|\.get\()\"([a-z_]+)\"", source)) - {"id", "first_name", "last_name"}
    assert len(read) > 20
    assert [column for column in sorted(read) if not changes_calculation_input({column: 1}, {column: 2})] == []
