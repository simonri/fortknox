"""Port of tests/pg/employee-opening-balances-categories.pg.test.ts (20260919130000_employee_opening_balances_vacation_categories
and 20260919130100_salary_line_items_vacation_category, 11 cases): the categorized vacation pools of a mid-year payroll
migration.

The pools on employee_opening_balances are bounded 0..40, the förskottsskuld is not negative and ytd_net may be unknown;
enforce_opening_balances_lock covers the new columns; employee_vacation_balances' pools are not negative; and
salary_line_items.vacation_category is a closed enum on vacation lines, with vacation_saved_year only on 'saved'.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, constraint_definition, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHECK_VIOLATION = "23514"
LOCKED = "låsta"


async def _seed(session: AsyncSession) -> tuple[Seeded, UUID]:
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


async def _insert_opening(
  session: AsyncSession,
  seeded: Seeded,
  employee_id: UUID,
  *,
  ytd_net: int | None = 216000,
  as_of: date | None = None,
  unpaid: float = 0,
  advance: float = 0,
  extra_paid: float = 0,
  debt: float = 0,
) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employee_opening_balances
        (id, company_id, employee_id, cutover_date, ytd_gross, ytd_tax, ytd_net, vacation_as_of_date, vacation_unpaid_days_remaining,
         vacation_advance_days_remaining, vacation_extra_paid_days_remaining, opening_advance_vacation_debt)
      VALUES (:id, :c, :e, '2026-09-01', 280000, 64000, :net, :as_of, :unpaid, :advance, :extra_paid, :debt)
    """),
    {
      "id": row_id,
      "c": seeded.company_id,
      "e": employee_id,
      "net": ytd_net,
      "as_of": as_of,
      "unpaid": unpaid,
      "advance": advance,
      "extra_paid": extra_paid,
      "debt": debt,
    },
  )
  return row_id


async def _seed_run(session: AsyncSession, seeded: Seeded, employee_id: UUID, status: str) -> UUID:
  """The employee's row on a September run; its id."""
  run_id, run_employee_id = uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, 9, '2026-09-25', :status)
    """),
    {"id": run_id, "c": seeded.company_id, "u": seeded.user_id, "status": status},
  )
  await session.execute(
    text("""
      INSERT INTO salary_run_employees (id, salary_run_id, employee_id, company_id, salary_type, monthly_salary, employment_degree)
      VALUES (:id, :r, :e, :c, 'monthly', 35000, 100)
    """),
    {"id": run_employee_id, "r": run_id, "e": employee_id, "c": seeded.company_id},
  )
  return run_employee_id


async def _insert_line(
  session: AsyncSession, seeded: Seeded, run_employee_id: UUID, *, category: str | None, item_type: str = "vacation", saved_year: str | None = None
) -> None:
  await session.execute(
    text("""
      INSERT INTO salary_line_items
        (id, salary_run_employee_id, company_id, item_type, description, quantity, amount, vacation_category, vacation_saved_year)
      VALUES (:id, :sre, :c, :type, 'Semester', 2, -3000, :category, :year)
    """),
    {"id": uuid4(), "sre": run_employee_id, "c": seeded.company_id, "type": item_type, "category": category, "year": saved_year},
  )


async def _row(session: AsyncSession, table: str, row_id: UUID, *columns: str) -> tuple[Any, ...]:
  return tuple((await session.execute(text(f"SELECT {', '.join(columns)} FROM {table} WHERE id = :id"), {"id": row_id})).one())


async def _set(session: AsyncSession, table: str, row_id: UUID, assignment: str) -> None:
  await session.execute(text(f"UPDATE {table} SET {assignment} WHERE id = :id"), {"id": row_id})


POOLS = (
  "vacation_as_of_date",
  "vacation_unpaid_days_remaining",
  "vacation_advance_days_remaining",
  "vacation_extra_paid_days_remaining",
  "opening_advance_vacation_debt",
)


class TestEmployeeOpeningBalancesCategorizedPools:
  async def test_stores_every_pool_the_as_of_date_and_the_forskottsskuld(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    row_id = await _insert_opening(session, seeded, employee_id, as_of=date(2026, 7, 31), unpaid=5, advance=3, extra_paid=2, debt=4500)
    assert await _row(session, "employee_opening_balances", row_id, *POOLS) == (date(2026, 7, 31), 5, 3, 2, 4500)

  async def test_defaults_a_legacy_insert_to_0_pools_and_a_null_as_of_date(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    row_id = uuid4()
    await session.execute(
      text("INSERT INTO employee_opening_balances (id, company_id, employee_id, cutover_date) VALUES (:id, :c, :e, '2026-09-01')"),
      {"id": row_id, "c": seeded.company_id, "e": employee_id},
    )
    assert await _row(session, "employee_opening_balances", row_id, *POOLS, "ytd_net") == (None, 0, 0, 0, 0, 0)

  async def test_bounds_each_day_pool_to_0_40_and_the_debt_to_at_least_0(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    for pools in ({"unpaid": 41}, {"unpaid": -1}, {"advance": 40.5}, {"extra_paid": -0.5}, {"debt": -1}):
      async with refused(session) as refusal:
        await _insert_opening(session, seeded, employee_id, **pools)
      assert refusal.sqlstate == CHECK_VIOLATION, pools
    await _insert_opening(session, seeded, employee_id, unpaid=40, advance=40, extra_paid=40, debt=0)

  async def test_accepts_an_unknown_historical_net_as_null_on_the_opening_row_and_the_payslip_snapshot(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    row_id = await _insert_opening(session, seeded, employee_id, ytd_net=None)
    assert await _row(session, "employee_opening_balances", row_id, "ytd_net") == (None,)

    run_employee_id = await _seed_run(session, seeded, employee_id, "draft")
    await _set(session, "salary_run_employees", run_employee_id, "ytd_net = NULL")
    assert await _row(session, "salary_run_employees", run_employee_id, "ytd_net") == (None,)


class TestEnforceOpeningBalancesLockCoversTheNewColumns:
  async def test_refuses_an_update_that_only_touches_a_new_pool_once_a_booked_run_exists(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    row_id = await _insert_opening(session, seeded, employee_id, unpaid=2)
    await _seed_run(session, seeded, employee_id, "booked")
    for assignment in ("vacation_unpaid_days_remaining = 3", "vacation_as_of_date = '2026-07-31'", "opening_advance_vacation_debt = 1"):
      async with refused(session, LOCKED) as refusal:
        await _set(session, "employee_opening_balances", row_id, assignment)
      assert refusal.sqlstate == CHECK_VIOLATION, assignment

  async def test_still_allows_the_pools_to_change_while_the_run_is_a_draft(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    row_id = await _insert_opening(session, seeded, employee_id, unpaid=2)
    await _seed_run(session, seeded, employee_id, "draft")
    await _set(session, "employee_opening_balances", row_id, "vacation_advance_days_remaining = 4")
    assert await _row(session, "employee_opening_balances", row_id, "vacation_advance_days_remaining") == (4,)


class TestEmployeeVacationBalancesPools:
  async def test_defaults_to_0_and_empty_and_refuses_negative_pools(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    row_id = uuid4()
    await session.execute(
      text("INSERT INTO employee_vacation_balances (id, company_id, employee_id, vacation_year_start) VALUES (:id, :c, :e, '2026-01-01')"),
      {"id": row_id, "c": seeded.company_id, "e": employee_id},
    )
    assert await _row(session, "employee_vacation_balances", row_id, "unpaid_days", "advance_days", "saved_days_taken") == (0, 0, {})
    for assignment in ("unpaid_days = -1", "advance_days = -1", "saved_days_taken = '[]'"):
      async with refused(session) as refusal:
        await _set(session, "employee_vacation_balances", row_id, assignment)
      assert refusal.sqlstate == CHECK_VIOLATION, assignment


class TestSalaryLineItemsVacationCategory:
  async def test_accepts_every_category_on_a_vacation_line_and_null_everywhere(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    run_employee_id = await _seed_run(session, seeded, employee_id, "draft")
    for category in ("paid", "extra_paid", "saved", "unpaid", "advance"):
      await _insert_line(session, seeded, run_employee_id, category=category)
    await _insert_line(session, seeded, run_employee_id, item_type="bonus", category=None)

  async def test_refuses_a_category_on_a_non_vacation_line_and_an_unknown_category(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    run_employee_id = await _seed_run(session, seeded, employee_id, "draft")
    for item_type, category in (("bonus", "paid"), ("vacation", "sparad")):
      async with refused(session) as refusal:
        await _insert_line(session, seeded, run_employee_id, item_type=item_type, category=category)
      assert (refusal.sqlstate, refusal.constraint) == (CHECK_VIOLATION, "salary_line_items_vacation_category_check")

  async def test_ties_vacation_saved_year_to_category_saved_and_a_four_digit_year(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed(session)
    run_employee_id = await _seed_run(session, seeded, employee_id, "draft")
    await _insert_line(session, seeded, run_employee_id, category="saved", saved_year="2025")
    for category, year in (("paid", "2025"), (None, "2025"), ("saved", "25")):
      async with refused(session) as refusal:
        await _insert_line(session, seeded, run_employee_id, category=category, saved_year=year)
      assert (refusal.sqlstate, refusal.constraint) == (CHECK_VIOLATION, "salary_line_items_vacation_saved_year_check")

  async def test_both_checks_are_validated_not_left_not_valid(self, session: AsyncSession) -> None:
    for name in ("salary_line_items_vacation_category_check", "salary_line_items_vacation_saved_year_check"):
      definition, validated = await constraint_definition(session, "salary_line_items", name)
      assert definition.startswith("CHECK"), name
      assert validated is True, name
