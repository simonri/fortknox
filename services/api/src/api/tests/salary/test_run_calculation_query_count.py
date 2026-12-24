"""Port of src/lib/salary/__tests__/run-calculation-query-count.test.ts (8 cases): how a salary calculation talks to the
database as the roster grows, and what it leaves behind when it stops part-way.

The inputs are read once per run and the derived lines written in bulk. What still grows with the roster is one update
per roster row (only the computed columns, so an edit made meanwhile survives) and the writes that touch rows only when
something changed (the Grundlön amount, a stale pay-type snapshot). The figures themselves are pinned by
test_run_calculation_golden.py.

The TS counted the requests of its in-memory database; here the statements the driver sends are counted. The failures
it injected are a trigger that refuses the insert and a table the statement cannot reach. PostgREST's 1000-row cap has
no counterpart in SQL: that case pins that the worked days are still two reads and none past the thousandth is lost."""

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from api.common import fetch as fetch_module
from api.salary import run_calculation
from api.salary.derive_absence_line_items import AbsenceLoadError
from api.salary.run_calculation import RunSalaryCalculationResult
from api.salary.tax_tables import clear_tax_table_cache
from api.tests.salary.conftest import refuse, rename_table
from api.tests.salary.payroll_fixtures import (
  PayrollDb,
  Row,
  absence,
  benefit,
  draft_run,
  employee,
  line,
  new_payroll,
  payroll_db,
  premium_rule,
  recurring,
  roster_row,
  skatteverket_fetch,
  worked,
)
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["new_payroll", "payroll_db"]

pytestmark = pytest.mark.asyncio

RUN = "run-count-2026-09"
SRE_0 = f"sre-{RUN}-emp-000"

# Reads: the run, rates, settings, roster, opening balances, prior pay, premium rules, absence (4), worked days (2),
# förmåner and recurring lines. Writes: five deletes, one insert and the run's totals.
RUN_LEVEL_STATEMENTS = 22


def roster(n: int, hourly_every: int = 3) -> dict[str, list[Row]]:
  """N employees, every `hourly_every`-th one hourly with three registered shifts; each monthly employee has a förmån, a
  recurring line, a sick day and a Grundlön line already at this month's amount. Four tax tables, two columns, one OB
  rule."""
  seed: dict[str, list[Row]] = {
    "company_settings": [{"salary_net_rounding": True, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN, 2026, 9, "2026-09-25")],
    "employees": [],
    "salary_run_employees": [],
    "salary_line_items": [],
    "salary_absence_days": [],
    "salary_worked_days": [],
    "shift_premium_rules": [premium_rule("rule-weekend", "OB helg", [6, 7], "00:00:00", "00:00:00", 50, "ob_weekend", 1)],
    "employee_benefits": [],
    "employee_recurring_lines": [],
  }
  for i in range(n):
    emp_id = f"emp-{i:03d}"
    hourly = i % hourly_every == hourly_every - 1
    salary = 30000 + i * 100
    emp = employee(
      emp_id,
      salary_type="hourly" if hourly else "monthly",
      monthly_salary=None if hourly else salary,
      hourly_rate=190 if hourly else None,
      tax_table_number=30 + i % 4,
      tax_column=2 if i % 5 == 4 else 1,
    )
    sre = roster_row(RUN, emp)
    base = ("hourly_salary", "Timlön", 0) if hourly else ("monthly_salary", "Grundlön", salary)
    seed["employees"].append(emp)
    seed["salary_run_employees"].append(sre)
    seed["salary_line_items"].append(line(sre["id"], f"li-{emp_id}-base", *base))
    if hourly:
      seed["salary_worked_days"] += worked(
        emp_id, [("2026-09-01", 8, "08:00:00", "16:00:00"), ("2026-09-02", 8, "14:00:00", "22:00:00"), ("2026-09-05", 6, "10:00:00", "16:00:00")]
      )
    else:
      seed["salary_absence_days"] += absence(emp_id, [("2026-09-08", "sick")])
      seed["employee_benefits"].append(benefit(f"ben-{emp_id}", emp_id, "meals", "Kostförmån", 1240))
      seed["employee_recurring_lines"].append(recurring(f"rec-{emp_id}", emp_id, "net_deduction_union", "Fackavgift", -450))
  return seed


type Statement = tuple[str, str]
_STATEMENT = re.compile(r"\s*(?:(SELECT)\b.*?\bFROM|(INSERT) INTO|(UPDATE)|(DELETE) FROM)\s+(\w+)", re.S)


@asynccontextmanager
async def recorded(session: AsyncSession) -> AsyncIterator[list[Statement]]:
  """(table, op) of each statement of the block, the savepoints around them left out."""
  statements: list[Statement] = []
  engine = session.get_bind().engine

  def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    if "SAVEPOINT" in statement:
      return
    found = _STATEMENT.match(statement)
    assert found, statement
    statements.append((found[5], next(op for op in found.groups()[:4] if op).lower()))

  event.listen(engine, "before_cursor_execute", record)
  try:
    yield statements
  finally:
    event.remove(engine, "before_cursor_execute", record)


async def calculate(db: PayrollDb) -> tuple[RunSalaryCalculationResult, list[Statement]]:
  clear_tax_table_cache()
  async with recorded(db.session) as statements:
    result = await db.calculate(RUN)
  return result, statements


def writes(statements: list[Statement]) -> list[Statement]:
  return [s for s in statements if s[1] != "select"]


class TestRunSalaryCalculationStatements:
  async def test_sends_a_fixed_set_of_statements_plus_one_roster_update_per_employee(
    self, payroll_db: PayrollDb, new_payroll: Callable[[], Awaitable[PayrollDb]]
  ) -> None:
    await payroll_db.seed(roster(10))
    larger = await new_payroll()
    await larger.seed(roster(90))
    small_result, small = await calculate(payroll_db)
    large_result, large = await calculate(larger)

    assert small_result.ok, small_result.details
    assert large_result.ok, large_result.details
    assert len(small) == RUN_LEVEL_STATEMENTS + 10
    assert len(large) == RUN_LEVEL_STATEMENTS + 90
    assert large.count(("salary_run_employees", "update")) == 90
    # One insert carries every derived line.
    assert large.count(("salary_line_items", "insert")) == 1

  async def test_keeps_an_edit_of_this_months_salary_made_while_the_run_was_calculated(
    self, payroll_db: PayrollDb, new_payroll: Callable[[], Awaitable[PayrollDb]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    control = await new_payroll()
    for db in (control, payroll_db):
      db.company_name = "company-count"
      await db.seed(roster(3))
    assert (await calculate(control))[0].ok

    write_outcome = run_calculation._write_outcome
    edited = []

    async def edit_first(session: AsyncSession, *args: Any) -> None:
      """After every read, before the first write: another session edits this month's salary on the draft."""
      edited.append(
        (
          await session.execute(
            text("UPDATE salary_run_employees SET monthly_salary = 45000 WHERE company_id = :c AND monthly_salary = 30000 RETURNING id"),
            {"c": payroll_db.company_id},
          )
        ).scalar_one()
      )
      await write_outcome(session, *args)

    monkeypatch.setattr(run_calculation, "_write_outcome", edit_first)
    result, _ = await calculate(payroll_db)
    assert result.ok, result.details
    assert payroll_db.named([str(row_id) for row_id in edited]) == [SRE_0]

    row = await payroll_db.one("salary_run_employees", SRE_0)
    control_row = await control.one("salary_run_employees", SRE_0)
    # The edit survives; every computed column is the calculation's.
    assert (row["monthly_salary"], control_row["monthly_salary"]) == (45000, 30000)
    own = {"monthly_salary": None, "created_at": None}
    assert {**row, **own} == {**control_row, **own}
    assert row["calculation_breakdown"] is not None
    assert row["gross_salary"] > 0

  async def test_fetches_each_tax_table_once_whatever_the_number_of_columns_used(self, payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    async def fetch(url: str, init: Any = None) -> Any:
      urls.append(url)
      return await skatteverket_fetch(url, init)

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    await payroll_db.seed(roster(10))
    result, _ = await calculate(payroll_db)
    assert result.ok, result.details
    # Tables 30-33 with columns 1 and 2: two section requests per table.
    assert len(urls) == 8

  async def test_reads_every_worked_day_past_the_thousandth(self, payroll_db: PayrollDb) -> None:
    # 350 hourly employees x 3 shifts = 1050 worked-day rows.
    await payroll_db.seed(roster(350, 1))
    result, statements = await calculate(payroll_db)

    assert result.ok, result.details
    # The window, and the late days carried to the run.
    assert statements.count(("salary_worked_days", "select")) == 2
    hours = [row["hours_worked"] for row in await payroll_db.rows("salary_run_employees")]
    assert (len(hours), set(hours)) == (350, {22})

  async def test_writes_nothing_when_an_employee_is_refused_part_way_through_the_roster(self, payroll_db: PayrollDb) -> None:
    seed = roster(6)
    # emp-004: a second förmån type next to a payment for a förmån.
    seed["employee_benefits"].append(benefit("ben-emp-004-housing", "emp-004", "housing", "Bostadsförmån", 2500, created_at="2026-01-03T08:00:00Z"))
    seed["employee_recurring_lines"].append(
      recurring("rec-emp-004-payment", "emp-004", "net_deduction_benefit_payment", "Egen betalning", -500, created_at="2026-01-03T08:00:00Z")
    )
    await payroll_db.seed(seed)

    result, statements = await calculate(payroll_db)

    assert (result.ok, result.code) == (False, "VALIDATION_ERROR")
    assert writes(statements) == []

  async def test_stops_at_a_failed_line_insert_before_the_roster_rows_and_the_run_totals(self, payroll_db: PayrollDb, session: AsyncSession) -> None:
    await payroll_db.seed(roster(6))
    await refuse(session, "salary_line_items", "BEFORE INSERT")

    result, statements = await calculate(payroll_db)

    assert (result.ok, result.code) == (False, "DATABASE_ERROR")
    assert ("salary_line_items", "insert") in statements
    assert ("salary_run_employees", "update") not in statements
    assert ("salary_runs", "update") not in statements
    assert all(row["calculation_breakdown"] is None for row in await payroll_db.rows("salary_run_employees"))
    assert (await payroll_db.one("salary_runs", RUN))["calculation_params"] is None

  async def test_answers_database_error_and_writes_nothing_when_a_run_level_read_fails(self, payroll_db: PayrollDb, session: AsyncSession) -> None:
    await payroll_db.seed(roster(6))
    await rename_table(session, "employee_benefits")

    result, statements = await calculate(payroll_db)

    assert (result.ok, result.code) == (False, "DATABASE_ERROR")
    assert (result.details["code"], result.details["message"]) == ("42P01", 'relation "employee_benefits" does not exist')
    assert writes(statements) == []

  async def test_lets_a_failed_absence_read_propagate_as_before(self, payroll_db: PayrollDb, session: AsyncSession) -> None:
    await payroll_db.seed(roster(6))
    await rename_table(session, "salary_absence_days")
    with pytest.raises(AbsenceLoadError, match="Failed to load absence"):
      await calculate(payroll_db)
