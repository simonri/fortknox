"""Port of tests/pg/employee-opening-balances.pg.test.ts (20260713101000_employee_opening_balances, 9 cases): the cutover
state of an employee's payroll in a mid-year migration.

- run: the UNIQUE and CHECK constraints, and enforce_opening_balances_lock, the lock derived from the employee's BOOKED
  salary runs (it opens again when the run is corrected).
- run (tenancy gate): 'members of another company cannot read the row' reads through the CompanyScoped hook
  (api.companies.scoping.company_scope).
- dropped (RLS, PLAN 4.1 step 4): 'table exists with RLS enabled and all four policies' asserts relrowsecurity and
  pg_policies, which Fortknox has neither of.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.import_export import EmployeeOpeningBalance
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOCKED = "låsta"


async def _seed_employee(session: AsyncSession) -> tuple[Seeded, UUID]:
  seeded = await seed_company(session)
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :c, :u, 'Test', 'Testsson', 'enc-payload', '0000', '2026-01-01')
    """),
    {"id": employee_id, "c": seeded.company_id, "u": seeded.user_id},
  )
  return seeded, employee_id


async def _insert_opening_balances(
  session: AsyncSession, seeded: Seeded, employee_id: UUID, *, ytd_gross: int = 210000, ytd_tax: int = 48000, karens: int = 1
) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employee_opening_balances
        (id, company_id, employee_id, cutover_date, ytd_gross, ytd_tax, ytd_net, vacation_paid_days_remaining, vacation_saved_days_by_year,
         opening_semester_liability, opening_semester_liability_avgifter, karens_periods_adjustment)
      VALUES (:id, :c, :e, '2026-07-01', :gross, :tax, 0, 12.5, CAST(:saved AS jsonb), 42000, 13196.4, :karens)
    """),
    {"id": row_id, "c": seeded.company_id, "e": employee_id, "gross": ytd_gross, "tax": ytd_tax, "karens": karens, "saved": '{"2025": 5}'},
  )
  return row_id


async def _seed_run(session: AsyncSession, seeded: Seeded, employee_id: UUID, status: str) -> UUID:
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, 7, '2026-07-25', :status)
    """),
    {"id": run_id, "c": seeded.company_id, "u": seeded.user_id, "status": status},
  )
  await session.execute(
    text("""
      INSERT INTO salary_run_employees (id, salary_run_id, employee_id, company_id, salary_type, monthly_salary, employment_degree)
      VALUES (:id, :r, :e, :c, 'monthly', 35000, 100)
    """),
    {"id": uuid4(), "r": run_id, "e": employee_id, "c": seeded.company_id},
  )
  return run_id


async def _set_gross(session: AsyncSession, row_id: UUID, gross: int) -> None:
  await session.execute(text("UPDATE employee_opening_balances SET ytd_gross = :g WHERE id = :id"), {"g": gross, "id": row_id})


class TestEmployeeOpeningBalancesSchema:
  async def test_enforces_one_row_per_company_and_employee(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    await _insert_opening_balances(session, seeded, employee_id)
    async with refused(session) as refusal:
      await _insert_opening_balances(session, seeded, employee_id)
    assert refusal.sqlstate == "23505"

  async def test_rejects_ytd_tax_exceeding_ytd_gross(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    async with refused(session) as refusal:
      await _insert_opening_balances(session, seeded, employee_id, ytd_gross=1000, ytd_tax=2000)
    assert refusal.sqlstate == "23514"

  async def test_rejects_karens_periods_adjustment_outside_0_10(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    async with refused(session) as refusal:
      await _insert_opening_balances(session, seeded, employee_id, karens=11)
    assert refusal.sqlstate == "23514"


class TestEmployeeOpeningBalancesIsolation:
  async def test_members_of_another_company_cannot_read_the_row(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    await _insert_opening_balances(session, seeded, employee_id)
    outsider = await seed_company(session)

    query = select(EmployeeOpeningBalance.id).where(EmployeeOpeningBalance.company_id == seeded.company_id)
    async with company_scope(session, seeded.user_id, seeded.company_id):
      assert len((await session.execute(query)).all()) == 1
    async with company_scope(session, outsider.user_id, outsider.company_id):
      assert len((await session.execute(query)).all()) == 0


class TestEnforceOpeningBalancesLock:
  async def test_blocks_insert_once_the_employee_has_a_booked_run(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    await _seed_run(session, seeded, employee_id, "booked")
    async with refused(session, LOCKED):
      await _insert_opening_balances(session, seeded, employee_id)

  async def test_blocks_update_once_the_employee_has_a_booked_run(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    row_id = await _insert_opening_balances(session, seeded, employee_id)
    await _seed_run(session, seeded, employee_id, "booked")
    async with refused(session, LOCKED):
      await _set_gross(session, row_id, 999999)

  async def test_unlocks_itself_when_the_only_booked_run_is_corrected(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    row_id = await _insert_opening_balances(session, seeded, employee_id)
    run_id = await _seed_run(session, seeded, employee_id, "booked")
    async with refused(session, LOCKED):
      await _set_gross(session, row_id, 250000)

    # The correction flow flips the run to 'corrected': the moment re-editing opening balances is legitimate again.
    await session.execute(text("UPDATE salary_runs SET status = 'corrected' WHERE id = :id"), {"id": run_id})
    await _set_gross(session, row_id, 250000)
    assert await scalar(session, "SELECT ytd_gross FROM employee_opening_balances WHERE id = :id", id=row_id) == 250000

  async def test_does_not_lock_on_draft_or_review_runs(self, session: AsyncSession) -> None:
    """Review runs are still editable payroll state: cutover values may change before the first booking."""
    seeded, employee_id = await _seed_employee(session)
    await _seed_run(session, seeded, employee_id, "review")
    await _insert_opening_balances(session, seeded, employee_id)
