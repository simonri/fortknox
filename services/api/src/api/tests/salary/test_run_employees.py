"""Port of src/lib/salary/__tests__/run-employees.test.ts (40 cases): add_employee_to_run,
follow_employee_salary_in_draft_runs, remove_employee_from_run and set_run_employee_salary on a draft run's roster.

The TS queued each read on a mock client and asserted the chain of tables touched. Here the run, the employee, the
roster row, its base line and the calendar days are rows. "Without touching the DB" is a run id that does not exist
answering VALIDATION_ERROR (the draft gate would have said SALARY_RUN_NOT_FOUND); "no insert" / "no update" is the
rows read back unchanged; the 23505 insert race is a statement the database refuses with that code.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.salary.run_employees import add_employee_to_run, follow_employee_salary_in_draft_runs, remove_employee_from_run, set_run_employee_salary
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, refuse, rename_table, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MONTHLY_EMPLOYEE: dict[str, Any] = {
  "employment_degree": 80,
  "monthly_salary": 35000,
  "hourly_rate": None,
  "salary_type": "monthly",
  "employment_type": "employee",
  "tax_table_number": 33,
  "tax_column": 1,
}


async def roster_count(session: AsyncSession, run_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_run_employees WHERE salary_run_id = :r", r=run_id)


class TestAddEmployeeToRun:
  async def test_returns_salary_run_not_found_for_a_missing_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(uuid4()), employee_id=str(eid))
    assert result == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}

  async def test_returns_salary_run_employees_not_draft_once_the_run_has_advanced(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))
    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_EMPLOYEES_NOT_DRAFT"
    assert result["details"] == {"current_status": "approved"}

  async def test_returns_employee_not_found_for_an_inactive_or_unknown_employee(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    inactive = await insert_employee(session, company, user.id, is_active=False, **MONTHLY_EMPLOYEE)
    for employee_id in (inactive, uuid4()):
      result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(employee_id))
      assert result == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_returns_salary_run_employee_duplicate_when_already_attached(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    sre = await insert_run_employee(session, company, run_id, eid)
    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))
    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_EMPLOYEE_DUPLICATE"
    assert result["details"] == {"salary_run_employee_id": str(sre)}

  async def test_attaches_with_a_pay_snapshot_and_seeds_the_base_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)

    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))

    assert result["ok"] is True
    sre = await row(session, "salary_run_employees", result["data"]["id"])
    assert (sre["salary_run_id"], sre["employee_id"], sre["company_id"]) == (run_id, eid, company)
    assert (sre["employment_degree"], sre["monthly_salary"], sre["salary_type"], sre["hours_worked"]) == (Decimal(80), Decimal(35000), "monthly", None)
    assert (sre["tax_table_number"], sre["tax_column"]) == (33, 1)
    line = (
      (
        await session.execute(
          text(
            "SELECT item_type, description, quantity, unit_price, amount, account_number, sort_order FROM salary_line_items WHERE salary_run_employee_id = :s"
          ),
          {"s": sre["id"]},
        )
      )
      .mappings()
      .one()
    )
    # Grundlön at the employment degree: 35 000 x 80 %.
    assert dict(line) == {
      "item_type": "monthly_salary",
      "description": "Grundlön",
      "quantity": None,
      "unit_price": None,
      "amount": Decimal("28000.00"),
      "account_number": None,
      "sort_order": 0,
    }

  async def test_dry_run_returns_the_would_be_snapshot_without_inserting(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)

    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid), dry_run=True)

    assert result["ok"] is True
    assert result["data"]["id"] is None
    assert str(result["data"]["employee_id"]) == str(eid)
    assert result["data"]["employment_degree"] == 80
    assert await roster_count(session, run_id) == 0
    assert await count(session, "SELECT count(*) FROM salary_line_items WHERE company_id = :c", c=company) == 0

  async def test_maps_a_23505_insert_race_to_salary_run_employee_duplicate(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    # The duplicate check passes, but the insert races.
    await refuse(session, "salary_run_employees", "BEFORE INSERT", "duplicate key", errcode="23505")

    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))

    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_EMPLOYEE_DUPLICATE"


class TestRemoveEmployeeFromRun:
  async def test_removes_an_attached_employee_from_a_draft_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    await insert_run_employee(session, company, run_id, eid)

    result = await remove_employee_from_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))

    assert result["ok"] is True
    assert result["data"]["deleted"] is True
    assert await roster_count(session, run_id) == 0

  async def test_returns_salary_run_employee_not_found_when_not_attached(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    result = await remove_employee_from_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))
    assert result == {"ok": False, "code": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}

  async def test_gates_on_draft_status(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="booked")
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    await insert_run_employee(session, company, run_id, eid)
    result = await remove_employee_from_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))
    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_EMPLOYEES_NOT_DRAFT"
    assert await roster_count(session, run_id) == 1

  async def test_dry_run_verifies_without_deleting(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    await insert_run_employee(session, company, run_id, eid)

    result = await remove_employee_from_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid), dry_run=True)

    assert result["ok"] is True
    assert await roster_count(session, run_id) == 1


class Roster:
  """A draft June 2026 run with one employee on it: the run employee `sre` and its base display line `line`."""

  def __init__(self, session: AsyncSession, company: UUID, run_id: UUID, employee_id: UUID, sre: UUID, line: UUID) -> None:
    self.session = session
    self.company = company
    self.run_id = run_id
    self.employee_id = employee_id
    self.sre = sre
    self.line = line

  async def set(self, **kwargs: Any) -> dict[str, Any]:
    return await set_run_employee_salary(self.session, company_id=self.company, salary_run_id=str(self.run_id), employee_id=str(self.employee_id), **kwargs)

  async def worked_day(self, work_date: str, hours: Any) -> None:
    await self.session.execute(
      text("INSERT INTO salary_worked_days (company_id, employee_id, work_date, hours) VALUES (:c, :e, :d, :h)"),
      {"c": self.company, "e": self.employee_id, "d": date.fromisoformat(work_date), "h": hours},
    )

  async def sre_row(self) -> dict[str, Any]:
    return await row(self.session, "salary_run_employees", self.sre)

  async def line_row(self) -> dict[str, Any]:
    return await row(self.session, "salary_line_items", self.line)


async def roster(session: AsyncSession, user: User, company: UUID, *, run: dict[str, Any] | None = None, hourly_rate: Any = None, **sre_values: Any) -> Roster:
  run_id = await insert_run(session, company, user.id, period_month=6, **(run or {}))
  hourly = sre_values.get("salary_type") == "hourly"
  eid = await insert_employee(session, company, user.id, **{**MONTHLY_EMPLOYEE, "salary_type": "hourly" if hourly else "monthly", "hourly_rate": hourly_rate})
  sre = await insert_run_employee(
    session,
    company,
    run_id,
    eid,
    **{"employment_degree": 80, "monthly_salary": 35000, "calculation_breakdown": '{"steps": []}', **sre_values},
  )
  line = await insert_line_item(
    session,
    company,
    sre,
    item_type="hourly_salary" if hourly else "monthly_salary",
    description="Timlön" if hourly else "Grundlön",
    amount=0 if hourly else 28000,
  )
  return Roster(session, company, run_id, eid, sre, line)


async def unknown_run(session: AsyncSession, company: UUID, **kwargs: Any) -> dict[str, Any]:
  """A call on a run that does not exist: VALIDATION_ERROR proves validation ran before any read."""
  return await set_run_employee_salary(session, company_id=company, salary_run_id=str(uuid4()), employee_id=str(uuid4()), **kwargs)


class TestSetRunEmployeeSalary:
  async def test_rejects_a_negative_salary_without_touching_the_db(self, session: AsyncSession, company: UUID) -> None:
    result = await unknown_run(session, company, monthly_salary=-1)
    assert result["ok"] is False
    assert result["code"] == "VALIDATION_ERROR"

  async def test_rejects_a_salary_above_salary_override_max_without_touching_the_db(self, session: AsyncSession, company: UUID) -> None:
    result = await unknown_run(session, company, monthly_salary=10_000_001)
    assert result["ok"] is False
    assert result["code"] == "VALIDATION_ERROR"

  async def test_rejects_an_overflow_scale_salary_instead_of_writing_infinity(self, session: AsyncSession, company: UUID) -> None:
    result = await unknown_run(session, company, monthly_salary=1e307)
    assert result["ok"] is False
    assert result["code"] == "VALIDATION_ERROR"

  async def test_returns_salary_run_not_found_for_a_missing_run(self, session: AsyncSession, company: UUID) -> None:
    assert await unknown_run(session, company, monthly_salary=45000) == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}

  async def test_gates_on_draft_status(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company, run={"status": "review"})
    result = await r.set(monthly_salary=45000)
    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_EMPLOYEES_NOT_DRAFT"

  async def test_returns_salary_run_employee_not_found_when_the_employee_is_not_on_the_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, period_month=6)
    eid = await insert_employee(session, company, user.id, **MONTHLY_EMPLOYEE)
    result = await set_run_employee_salary(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid), monthly_salary=45000)
    assert result == {"ok": False, "code": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}

  async def test_updates_the_per_run_salary_and_refreshes_the_display_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company)

    result = await r.set(monthly_salary=45000.005)

    assert result["ok"] is True
    assert result["data"]["previous_monthly_salary"] == 35000
    assert result["data"]["monthly_salary"] == 45000.01  # roundOre applied
    assert result["data"]["salary_run_employee_id"] == str(r.sre)
    sre = await r.sre_row()
    assert sre["monthly_salary"] == Decimal("45000.01")
    assert sre["calculation_breakdown"] is None
    # The Grundlön display line at the employment degree: 45 000,01 x 80 %.
    assert (await r.line_row())["amount"] == Decimal("36000.01")

  async def test_accepts_0_as_an_intentional_nollkorning(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company)
    result = await r.set(monthly_salary=0)
    assert result["ok"] is True
    assert result["data"]["monthly_salary"] == 0
    assert (await r.sre_row())["monthly_salary"] == 0

  async def test_rejects_monthly_salary_on_an_hourly_row_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    """The engine would ignore it."""
    r = await roster(session, user, company, salary_type="hourly", hours_worked=None)

    result = await r.set(monthly_salary=45000)

    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_SALARY_FIELD_MISMATCH"
    assert (await r.sre_row())["monthly_salary"] == 35000

  async def test_rejects_hours_worked_on_a_monthly_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company, hours_worked=None)
    result = await r.set(hours_worked=160)
    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_SALARY_FIELD_MISMATCH"

  async def test_rejects_both_fields_neither_field_and_out_of_range_hours_without_touching_the_db(self, session: AsyncSession, company: UUID) -> None:
    both = await unknown_run(session, company, monthly_salary=1000, hours_worked=10)
    neither = await unknown_run(session, company)
    too_many = await unknown_run(session, company, hours_worked=745)
    negative = await unknown_run(session, company, hours_worked=-1)
    for result in (both, neither, too_many, negative):
      assert result["ok"] is False
      assert result["code"] == "VALIDATION_ERROR"

  async def test_refuses_hours_worked_when_the_period_already_has_calendar_days(self, session: AsyncSession, user: User, company: UUID) -> None:
    """They win at calculation."""
    r = await roster(session, user, company, salary_type="hourly", hours_worked=None)
    await r.worked_day("2026-06-02", 8)
    await r.worked_day("2026-06-03", "7.5")

    result = await r.set(hours_worked=160)

    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_HOURS_FROM_CALENDAR"
    assert result["details"] == {"calendar_hours": Decimal("15.5"), "period_start": "2026-06-01", "period_end": "2026-06-30"}
    assert (await r.sre_row())["hours_worked"] is None

  async def test_refuses_hours_worked_on_any_calendar_row_even_one_summing_to_zero_hours(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company, salary_type="hourly", hours_worked=None)
    # The schema keeps hours in (0, 24]; the TS's queued zero-hour row is made by lifting that check inside the test's
    # transaction, so the case still pins that any row refuses, not a positive sum.
    await session.execute(text("ALTER TABLE salary_worked_days DROP CONSTRAINT salary_worked_days_hours_check"))
    await r.worked_day("2026-06-02", 0)

    result = await r.set(hours_worked=160)

    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_HOURS_FROM_CALENDAR"
    assert result["details"]["calendar_hours"] == 0
    sre = await r.sre_row()
    assert sre["hours_worked"] is None
    assert sre["calculation_breakdown"] is not None

  async def test_checks_calendar_days_in_the_run_avvikelseperiod_not_the_pay_month(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(
      session,
      user,
      company,
      run={"deviation_period_start": date(2026, 5, 1), "deviation_period_end": date(2026, 5, 31)},
      salary_type="hourly",
      hours_worked=None,
    )
    await r.worked_day("2026-05-12", 8)

    result = await r.set(hours_worked=160)

    assert result["ok"] is False
    assert result["details"]["period_start"] == "2026-05-01"
    assert result["details"]["period_end"] == "2026-05-31"

  async def test_refuses_hours_worked_when_the_employee_has_no_hourly_rate_before_any_write(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company, salary_type="hourly", hours_worked=None, hourly_rate=None)

    result = await r.set(hours_worked=160)

    assert result["ok"] is False
    assert result["code"] == "SALARY_RUN_HOURLY_RATE_MISSING", result
    sre = await r.sre_row()
    assert (sre["hours_worked"], sre["calculation_breakdown"]) == (None, {"steps": []})
    line = await r.line_row()
    assert (line["amount"], line["quantity"]) == (0, None)

  async def test_sets_hours_worked_on_an_hourly_row_and_reprices_the_timlon_display_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company, salary_type="hourly", monthly_salary=0, hours_worked=None, hourly_rate=210.5)

    result = await r.set(hours_worked=160.333)

    assert result["ok"] is True
    assert result["data"]["previous_hours_worked"] is None
    assert result["data"]["hours_worked"] == 160.33
    assert result["data"]["hourly_rate"] == 210.5
    assert result["data"]["monthly_salary"] == 0
    sre = await r.sre_row()
    assert (sre["hours_worked"], sre["calculation_breakdown"]) == (Decimal("160.33"), None)
    line = await r.line_row()
    assert (line["amount"], line["quantity"], line["unit_price"]) == (Decimal("33749.47"), Decimal("160.33"), Decimal("210.5"))

  async def test_dry_run_for_hours_resolves_the_change_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company, salary_type="hourly", hours_worked=120, monthly_salary=0, hourly_rate=200)

    result = await r.set(hours_worked=150, dry_run=True)

    assert result["ok"] is True
    assert result["data"]["previous_hours_worked"] == 120
    assert result["data"]["hours_worked"] == 150
    assert (await r.sre_row())["hours_worked"] == 120

  async def test_dry_run_resolves_old_and_new_salary_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await roster(session, user, company)

    result = await r.set(monthly_salary=45000, dry_run=True)

    assert result["ok"] is True
    assert result["data"]["previous_monthly_salary"] == 35000
    assert result["data"]["monthly_salary"] == 45000
    assert (await r.sre_row())["monthly_salary"] == 35000
    assert (await r.line_row())["amount"] == 28000


class TestLivePayTypeAndLateDays:
  async def test_gives_an_hourly_employee_no_monthly_salary_on_the_run_even_with_one_left_on_the_employee(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    """A monthly figure kept on the employee from before the switch to timlön (crm#1337)."""
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, **{**MONTHLY_EMPLOYEE, "salary_type": "hourly", "monthly_salary": 28000, "hourly_rate": 185})
    result = await add_employee_to_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid), hours_worked=10)

    assert result["ok"] is True
    stored = await row(session, "salary_run_employees", result["data"]["id"])
    assert (stored["salary_type"], stored["monthly_salary"]) == ("hourly", 0)
    lines = "SELECT item_type, quantity, unit_price, amount FROM salary_line_items WHERE salary_run_employee_id = :s"
    [timlon] = (await session.execute(text(lines), {"s": stored["id"]})).all()
    assert tuple(timlon) == ("hourly_salary", 10, 185, 1850)

  async def test_accepts_monthly_salary_when_the_employee_moved_to_monthly_pay_after_joining(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, salary_type="monthly")
    sre = await insert_run_employee(session, company, run_id, eid, salary_type="hourly", monthly_salary=0, employment_degree=80)
    await insert_line_item(session, company, sre, item_type="hourly_salary", description="Timlön", amount=0)
    ids = {"company_id": company, "salary_run_id": str(run_id), "employee_id": str(eid)}

    result = await set_run_employee_salary(session, **ids, monthly_salary=30000, has_monthly=True, has_hours=False)

    assert (result["ok"], result["data"]["salary_type"], result["data"]["monthly_salary"]) == (True, "monthly", 30000)
    stored = await row(session, "salary_run_employees", sre)
    assert (stored["salary_type"], stored["monthly_salary"]) == ("monthly", 30000)
    lines = (await session.execute(text("SELECT item_type, amount, account_number FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})).all()
    # The old Timlön row is gone, the new one priced at the degree: 30 000 x 80 %.
    assert [tuple(li) for li in lines] == [("monthly_salary", Decimal("24000.00"), None)]

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_refuses_removal_while_late_days_are_carried_to_the_run(self, session: AsyncSession, user: User, company: UUID, dry_run: bool) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid)
    late = {"company_id": company, "employee_id": eid, "hours": 8, "carried_to_run_id": run_id}
    for day in (date(2026, 10, 20), date(2026, 10, 19)):
      await insert_row(session, "salary_absence_days", {**late, "absence_date": day, "absence_type": "vab"})
    await insert_row(session, "salary_worked_days", {**late, "work_date": date(2026, 10, 21)})
    result = await remove_employee_from_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid), dry_run=dry_run)
    late_dates = ["2026-10-19", "2026-10-20", "2026-10-21"]
    assert result == {"ok": False, "code": "SALARY_RUN_EMPLOYEE_HAS_LATE_DAYS", "details": {"late_dates": late_dates}}
    assert (await row(session, "salary_run_employees", sre))["id"] == sre

  async def test_a_correction_run_also_answers_for_the_late_days_carried_to_the_run_it_corrects(self, session: AsyncSession, user: User, company: UUID) -> None:
    original = await insert_run(session, company, user.id, status="corrected")
    run_id = await insert_run(session, company, user.id, is_correction=True, corrects_run_id=original)
    eid = await insert_employee(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid)
    late = {"company_id": company, "employee_id": eid, "absence_date": date(2026, 6, 10), "absence_type": "vab", "hours": 8, "carried_to_run_id": original}
    await insert_row(session, "salary_absence_days", late)

    result = await remove_employee_from_run(session, company_id=company, salary_run_id=str(run_id), employee_id=str(eid))

    assert result == {"ok": False, "code": "SALARY_RUN_EMPLOYEE_HAS_LATE_DAYS", "details": {"late_dates": ["2026-06-10"]}}
    assert (await row(session, "salary_run_employees", sre))["id"] == sre

  async def test_a_dry_run_checks_against_the_live_pay_type_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    r = await moved_to_monthly_pay(session, user, company)
    before = (await r.sre_row(), await r.line_row())
    result = await r.set(monthly_salary=30000, dry_run=True)
    assert (result["ok"], result["data"]["salary_type"]) == (True, "monthly")
    assert (await r.sre_row(), await r.line_row()) == before

  async def test_still_refuses_hours_on_an_employee_who_is_paid_monthly_now_even_with_a_stale_hourly_snapshot(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    r = await moved_to_monthly_pay(session, user, company)
    result = await r.set(hours_worked=160)
    assert result == {"ok": False, "code": "SALARY_RUN_SALARY_FIELD_MISMATCH", "details": {"salary_type": "monthly"}}


async def moved_to_monthly_pay(session: AsyncSession, user: User, company: UUID) -> Roster:
  """The snapshot says hourly (taken when the employee joined the run); the employee is paid monthly now."""
  r = await roster(session, user, company, salary_type="hourly", monthly_salary=0, hours_worked=None)
  await session.execute(text("UPDATE employees SET salary_type = 'monthly' WHERE id = :e"), {"e": r.employee_id})
  return r


class TestFollowEmployeeSalaryInDraftRuns:
  """crm#1337. The TS asserted the filters of each statement; here the rows they must leave alone stand beside the ones
  that follow."""

  MONTHLY: dict[str, Any] = {"salary_type": "monthly", "monthly_salary": 30000, "employment_degree": 80}
  RAISED: dict[str, Any] = {**MONTHLY, "monthly_salary": 32000}

  async def employee(self, session: AsyncSession, user: User, company: UUID) -> UUID:
    return await insert_employee(session, company, user.id, **{**MONTHLY_EMPLOYEE, "monthly_salary": 32000})

  async def payslip(self, session: AsyncSession, user: User, company: UUID, eid: UUID, month: int, status: str = "draft", **values: Any) -> UUID:
    """A calculated payslip at the old salary, with its Grundlön line and a bonus."""
    run_id = await insert_run(session, company, user.id, period_month=month, status=status)
    figures = {"monthly_salary": 30000, "employment_degree": 80, "calculation_breakdown": '{"steps": []}', **values}
    sre = await insert_run_employee(session, company, run_id, eid, **figures)
    await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=24000)
    await insert_line_item(session, company, sre, item_type="bonus", description="Bonus", amount=500)
    return sre

  async def figures(self, session: AsyncSession, sre: UUID) -> tuple[Any, ...]:
    """(monthly salary, Grundlön, bonus)."""
    lines = await session.execute(text("SELECT item_type, amount FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})
    amounts: dict[str, Any] = dict(tuple(line) for line in lines)
    return (await row(session, "salary_run_employees", sre))["monthly_salary"], amounts["monthly_salary"], amounts["bonus"]

  async def follow(self, session: AsyncSession, company: UUID, eid: UUID, current: dict[str, Any]) -> dict[str, Any]:
    return await follow_employee_salary_in_draft_runs(session, company_id=company, employee_id=str(eid), previous=self.MONTHLY, current=current)

  async def test_sets_the_new_salary_on_draft_rows_still_holding_the_old_one(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await self.employee(session, user, company)
    drafts = [await self.payslip(session, user, company, eid, month) for month in (6, 7)]
    booked = await self.payslip(session, user, company, eid, 5, "booked")
    # Any other figure is a salary typed in the run: kept.
    typed = await self.payslip(session, user, company, eid, 8, monthly_salary=45000)
    colleague = await self.payslip(session, user, company, await insert_employee(session, company, user.id, personnummer="198502021234"), 9)

    result = await self.follow(session, company, eid, self.RAISED)

    assert result["ok"] is True
    assert set(result["data"]["salary_run_employee_ids"]) == {str(sre) for sre in drafts}
    # The display line at the employee's degree, as the calculation prices it: 32 000 x 80 %.
    assert [await self.figures(session, sre) for sre in drafts] == [(32000, 25600, 500)] * 2
    assert [await self.figures(session, sre) for sre in (booked, typed, colleague)] == [(30000, 24000, 500), (45000, 24000, 500), (30000, 24000, 500)]

  async def test_touches_no_line_when_no_draft_row_still_held_the_old_salary(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await self.employee(session, user, company)
    typed = await self.payslip(session, user, company, eid, 6, monthly_salary=45000)
    assert await self.follow(session, company, eid, self.RAISED) == {"ok": True, "data": {"salary_run_employee_ids": []}}
    assert await self.figures(session, typed) == (45000, 24000, 500)

  async def test_writes_nothing_without_a_draft_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await self.employee(session, user, company)
    booked = await self.payslip(session, user, company, eid, 6, "booked")
    assert await self.follow(session, company, eid, self.RAISED) == {"ok": True, "data": {"salary_run_employee_ids": []}}
    assert await self.figures(session, booked) == (30000, 24000, 500)

  async def test_reads_nothing_for_an_unchanged_salary_or_an_employee_paid_hourly(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    for current in ({**self.MONTHLY, "employment_degree": 100}, {"salary_type": "hourly", "monthly_salary": 32000, "employment_degree": 100}):
      assert await self.follow(session, company, uuid4(), current) == {"ok": True, "data": {"salary_run_employee_ids": []}}

  async def test_reports_a_failed_read_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await self.employee(session, user, company)
    draft = await self.payslip(session, user, company, eid, 6)
    await rename_table(session, "salary_runs")
    result = await self.follow(session, company, eid, self.RAISED)
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")
    assert await self.figures(session, draft) == (30000, 24000, 500)
