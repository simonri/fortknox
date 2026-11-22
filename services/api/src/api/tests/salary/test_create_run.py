"""Port of src/lib/salary/__tests__/create-run.test.ts (10 cases): create_salary_run_with_employees.

The TS recorded inserts on a purpose-built mock; here the run, its roster and its base lines are rows. The failing
line-item insert and the unreadable 23505 winner are statements the database refuses (tests/salary/conftest.refuse).
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.create_run import SalaryRunExistsError, create_salary_run_with_employees
from api.salary.deviation_period import SalaryDeviationPeriodError
from api.tests.salary.conftest import count, insert_employee, insert_run, refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def monthly_employee(session: AsyncSession, company: UUID, user: User, pnr: str = "199001011001", **values: Any) -> UUID:
  defaults: dict[str, Any] = {
    "salary_type": "monthly",
    "monthly_salary": 35000,
    "employment_degree": 100,
    "employment_start": date(2025, 1, 1),
    "tax_table_number": 33,
    "tax_column": 1,
  }
  return await insert_employee(session, company, user.id, personnummer=pnr, **{**defaults, **values})


async def run_row(session: AsyncSession, run_id: Any) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM salary_runs WHERE id = CAST(:id AS uuid)"), {"id": str(run_id)})).mappings().one())


async def deviation_setting(session: AsyncSession, company: UUID, value: str) -> None:
  await session.execute(text("UPDATE company_settings SET salary_deviation_period = :v WHERE company_id = :c"), {"c": company, "v": value})


class TestCreateSalaryRunWithEmployees:
  async def test_passes_voucher_series_and_notes_through_to_the_run_insert(self, session: AsyncSession, user: User, company: UUID) -> None:
    await monthly_employee(session, company, user)
    result = await create_salary_run_with_employees(
      session, company, user.id, period_year=2026, period_month=6, payment_date="2026-06-25", voucher_series="L", notes="Juni"
    )
    stored = await run_row(session, result.run["id"])
    assert (stored["voucher_series"], stored["notes"], stored["period_year"], stored["period_month"]) == ("L", "Juni", 2026, 6)

  async def test_omits_voucher_series_and_notes_when_not_provided(self, session: AsyncSession, user: User, company: UUID) -> None:
    await monthly_employee(session, company, user)
    result = await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=6, payment_date="2026-06-25")
    stored = await run_row(session, result.run["id"])
    # The DB defaults apply ('A' / NULL): the MCP path is unchanged.
    assert (stored["voucher_series"], stored["notes"]) == ("A", None)

  async def test_snapshots_the_pay_month_as_the_avvikelseperiod_without_a_setting(self, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    await monthly_employee(session, company, user)
    result = await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=9, payment_date="2026-09-25")
    stored = await run_row(session, result.run["id"])
    assert (str(stored["deviation_period_start"]), str(stored["deviation_period_end"])) == ("2026-09-01", "2026-09-30")
    assert (result.deviation_window.start, result.deviation_window.end) == ("2026-09-01", "2026-09-30")

  async def test_reads_the_previous_month_when_the_company_setting_says_so(self, session: AsyncSession, user: User, company: UUID) -> None:
    await deviation_setting(session, company, "previous_month")
    await monthly_employee(session, company, user)
    result = await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=9, payment_date="2026-09-25")
    stored = await run_row(session, result.run["id"])
    assert (str(stored["deviation_period_start"]), str(stored["deviation_period_end"])) == ("2026-08-01", "2026-08-31")

  async def test_explicit_dates_win_over_the_setting(self, session: AsyncSession, user: User, company: UUID) -> None:
    await deviation_setting(session, company, "previous_month")
    await monthly_employee(session, company, user)
    result = await create_salary_run_with_employees(
      session,
      company,
      user.id,
      period_year=2026,
      period_month=9,
      payment_date="2026-09-25",
      deviation_period_start="2026-08-16",
      deviation_period_end="2026-09-15",
    )
    stored = await run_row(session, result.run["id"])
    assert (str(stored["deviation_period_start"]), str(stored["deviation_period_end"])) == ("2026-08-16", "2026-09-15")

  async def test_refuses_a_window_another_live_run_already_reads_before_inserting(self, session: AsyncSession, user: User, company: UUID) -> None:
    await deviation_setting(session, company, "previous_month")
    await monthly_employee(session, company, user)
    august = await insert_run(session, company, user.id, period_month=8)
    with pytest.raises(SalaryDeviationPeriodError) as raised:
      await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=9, payment_date="2026-09-25")
    assert raised.value.code == "SALARY_RUN_DEVIATION_PERIOD_OVERLAP"
    assert raised.value.details["conflicting_run_id"] == str(august)
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE company_id = :c", c=company) == 1

  async def test_filters_employees_whose_employment_does_not_overlap_the_period(self, session: AsyncSession, user: User, company: UUID) -> None:
    current = await monthly_employee(session, company, user)
    await monthly_employee(session, company, user, "199001011002", employment_start=date(2026, 8, 1))
    await monthly_employee(session, company, user, "199001011003", employment_end=date(2026, 5, 31))
    result = await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=6, payment_date="2026-06-25")
    assert result.employee_count == 1
    roster = (await session.execute(text("SELECT employee_id FROM salary_run_employees WHERE salary_run_id = :r"), {"r": result.run["id"]})).scalars().all()
    assert list(roster) == [current]

  async def test_compensating_deletes_the_run_when_a_child_insert_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    await monthly_employee(session, company, user)
    await refuse(session, "salary_line_items", "BEFORE INSERT", message="line item boom")
    with pytest.raises(RuntimeError, match="line item boom"):
      await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=6, payment_date="2026-06-25")
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE company_id = :c", c=company) == 0
    assert await count(session, "SELECT count(*) FROM salary_run_employees WHERE company_id = :c", c=company) == 0


class TestSeededBaseLines:
  """Not in the TS test (it mocked getLineItemAccount): the base line each employee gets."""

  async def test_seeds_the_degree_adjusted_monthly_pay_and_an_hourly_zero_line(self, session: AsyncSession, user: User, company: UUID) -> None:
    part_time = await monthly_employee(session, company, user, monthly_salary=40000, employment_degree=50)
    owner = await insert_employee(
      session, company, user.id, personnummer="199001011002", salary_type="hourly", hourly_rate=200, employment_type="company_owner"
    )
    await insert_employee(session, company, user.id, personnummer="199001011003", is_active=False)
    result = await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=7, payment_date="2026-07-25")
    assert result.employee_count == 2
    lines = (
      await session.execute(
        text("""
          SELECT sre.employee_id, li.item_type, li.description, li.amount, li.account_number, li.is_taxable, li.sort_order FROM salary_line_items li
          JOIN salary_run_employees sre ON sre.id = li.salary_run_employee_id WHERE sre.salary_run_id = :r ORDER BY li.amount DESC
        """),
        {"r": result.run["id"]},
      )
    ).all()
    assert [(r[0], r[1], r[2], float(r[3]), r[4], r[5], r[6]) for r in lines] == [
      (part_time, "monthly_salary", "Grundlön", 20000, "7210", True, 0),
      (owner, "hourly_salary", "Timlön", 0, "7220", True, 0),
    ]


class TestDuplicatePeriod:
  async def test_throws_salary_run_exists_error_naming_the_existing_run_and_its_status(self, session: AsyncSession, user: User, company: UUID) -> None:
    existing = await insert_run(session, company, user.id, period_month=6, status="review")
    # A corrected original coexists with its correction: the read-back skips it.
    await insert_run(session, company, user.id, period_month=6, status="corrected")
    # A window of its own, so the insert reaches the partial unique index instead of the overlap guard.
    with pytest.raises(SalaryRunExistsError) as raised:
      await create_salary_run_with_employees(
        session,
        company,
        user.id,
        period_year=2026,
        period_month=6,
        payment_date="2026-06-25",
        deviation_period_start="2026-08-01",
        deviation_period_end="2026-08-31",
      )
    assert (raised.value.existing_id, raised.value.existing_status) == (str(existing), "review")
    assert str(raised.value) == f"Salary run already exists for this period (id {existing}, status review)"

  async def test_keeps_the_bare_message_when_the_winner_cannot_be_read_back(self, session: AsyncSession, user: User, company: UUID) -> None:
    await refuse(session, "salary_runs", "BEFORE INSERT", message="duplicate key value violates unique constraint", errcode="23505")
    with pytest.raises(SalaryRunExistsError) as raised:
      await create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=6, payment_date="2026-06-25")
    assert str(raised.value) == "Salary run already exists for this period"
    assert raised.value.existing_id is None
