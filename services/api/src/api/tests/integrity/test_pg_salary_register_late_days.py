"""Port of tests/pg/salary-register-late-days.pg.test.ts (20261125183000_salary_register_late_days, 7 cases): a
register day known after its run was paid or declared is carried to a later run (carried_to_run_id,
api.salary.late_days). The database keeps the link inside the company and refuses to delete a run late days still
point at, so a day is never left deducted by no run."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_salary_run
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ABSENCE_FKEY = "salary_absence_days_carried_to_run_fkey"
WORKED_FKEY = "salary_worked_days_carried_to_run_fkey"
OCTOBER_19 = date(2026, 10, 19)


@dataclass(frozen=True, slots=True)
class Register:
  company_id: UUID
  employee_id: UUID
  november_id: UUID


async def _seed(session: AsyncSession) -> Register:
  s = await seed_company(session)
  employee_id = await insert_employee(session, s.company_id, s.user_id)
  await insert_salary_run(
    session,
    s.company_id,
    s.user_id,
    payment_date=date(2026, 10, 23),
    status="booked",
    deviation_period_start=date(2026, 10, 1),
    deviation_period_end=date(2026, 10, 31),
  )
  november_id = await insert_salary_run(
    session,
    s.company_id,
    s.user_id,
    period_month=11,
    payment_date=date(2026, 11, 25),
    deviation_period_start=date(2026, 11, 1),
    deviation_period_end=date(2026, 11, 30),
  )
  return Register(s.company_id, employee_id, november_id)


async def _insert_absence(session: AsyncSession, register: Register, day: date, carried_to: UUID | None) -> tuple[UUID, int | None]:
  row_id = uuid4()
  await insert_row(
    session,
    "salary_absence_days",
    {
      "id": row_id,
      "company_id": register.company_id,
      "employee_id": register.employee_id,
      "absence_date": day,
      "absence_type": "parental",
      "hours": 8,
      "carried_to_run_id": carried_to,
    },
  )
  return row_id, await scalar(session, "SELECT franvaro_specifikationsnummer FROM salary_absence_days WHERE id = :id", id=row_id)


async def _insert_worked(session: AsyncSession, register: Register, day: date, carried_to: UUID | None) -> None:
  await insert_row(
    session,
    "salary_worked_days",
    {
      "company_id": register.company_id,
      "employee_id": register.employee_id,
      "work_date": day,
      "hours": 8,
      "carried_to_run_id": carried_to,
    },
  )


async def _delete_run(session: AsyncSession, run_id: UUID) -> None:
  await session.execute(text("DELETE FROM salary_runs WHERE id = :id"), {"id": run_id})


class TestCarriedToRunId:
  async def test_is_a_nullable_column_with_a_composite_no_action_foreign_key_to_the_run_of_the_same_company(self, session: AsyncSession) -> None:
    columns = await session.execute(
      text("""
        SELECT table_name, is_nullable FROM information_schema.columns
        WHERE table_schema = 'public' AND column_name = 'carried_to_run_id'
          AND table_name IN ('salary_absence_days', 'salary_worked_days')
        ORDER BY table_name
      """)
    )
    assert [tuple(row) for row in columns] == [("salary_absence_days", "YES"), ("salary_worked_days", "YES")]

    foreign_keys = await session.execute(
      text("""
        SELECT conname, confdeltype::text, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conname IN (:absence, :worked) ORDER BY conname
      """),
      {"absence": ABSENCE_FKEY, "worked": WORKED_FKEY},
    )
    # 'a' = NO ACTION: a delete of the run is refused while late days point at it.
    definition = "FOREIGN KEY (carried_to_run_id, company_id) REFERENCES salary_runs(id, company_id)"
    assert [tuple(row) for row in foreign_keys] == [(ABSENCE_FKEY, "a", definition), (WORKED_FKEY, "a", definition)]

  async def test_stores_a_day_with_no_carry_as_every_day_before(self, session: AsyncSession) -> None:
    register = await _seed(session)
    await _insert_absence(session, register, date(2026, 11, 2), None)
    await _insert_worked(session, register, date(2026, 11, 2), None)
    for table in ("salary_absence_days", "salary_worked_days"):
      stored = await scalar(session, f"SELECT count(*) FROM {table} WHERE company_id = :c AND carried_to_run_id IS NULL", c=register.company_id)
      assert stored == 1, table

  async def test_carries_a_late_october_day_to_november_and_still_numbers_its_franvarouppgift_in_october(self, session: AsyncSession) -> None:
    register = await _seed(session)
    _, first = await _insert_absence(session, register, OCTOBER_19, register.november_id)
    _, second = await _insert_absence(session, register, date(2026, 10, 20), register.november_id)
    # The FK822 bucket is the absence date's month, carried or not.
    assert (first, second) == (1, 2)
    await _insert_worked(session, register, OCTOBER_19, register.november_id)

  async def test_refuses_a_carry_to_another_companys_run(self, session: AsyncSession) -> None:
    register = await _seed(session)
    other = await _seed(session)
    async with refused(session) as refusal:
      await _insert_absence(session, register, OCTOBER_19, other.november_id)
    assert (refusal.sqlstate, refusal.constraint) == ("23503", ABSENCE_FKEY)
    async with refused(session) as refusal:
      await _insert_worked(session, register, OCTOBER_19, other.november_id)
    assert (refusal.sqlstate, refusal.constraint) == ("23503", WORKED_FKEY)

  async def test_refuses_a_carry_to_a_run_that_does_not_exist(self, session: AsyncSession) -> None:
    register = await _seed(session)
    async with refused(session) as refusal:
      await _insert_absence(session, register, OCTOBER_19, uuid4())
    assert (refusal.sqlstate, refusal.constraint) == ("23503", ABSENCE_FKEY)

  async def test_refuses_to_delete_the_run_late_days_are_carried_to_naming_the_constraint_the_app_maps(self, session: AsyncSession) -> None:
    absent = await _seed(session)
    await _insert_absence(session, absent, OCTOBER_19, absent.november_id)
    async with refused(session, ABSENCE_FKEY) as refusal:
      await _delete_run(session, absent.november_id)
    assert refusal.sqlstate == "23503"

    worked = await _seed(session)
    await _insert_worked(session, worked, OCTOBER_19, worked.november_id)
    async with refused(session, WORKED_FKEY) as refusal:
      await _delete_run(session, worked.november_id)
    assert refusal.sqlstate == "23503"

  async def test_deletes_the_run_once_its_late_days_are_gone(self, session: AsyncSession) -> None:
    register = await _seed(session)
    day_id, _ = await _insert_absence(session, register, OCTOBER_19, register.november_id)
    await session.execute(text("DELETE FROM salary_absence_days WHERE id = :id"), {"id": day_id})
    await _delete_run(session, register.november_id)
    assert await scalar(session, "SELECT count(*) FROM salary_runs WHERE id = :id", id=register.november_id) == 0
