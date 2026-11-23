"""Port of tests/pg/employees-jamkning-check.pg.test.ts (20260904120000_employees_jamkning_dates_check, 20 cases): the
jämkning both-dates invariant as the CHECK employees_jamkning_dates_check, the backstop under the application validator
(api.salary.jamkning_rules). All cases run.

- The concurrent-PATCH race needs two transactions that really overlap, so it runs on two raw connections to a scratch
  database of this module's own (as test_pg_kontantmetod_cutoff_unique.py).
- The legacy cases seed a row stored before the constraint by dropping it and re-adding it NOT VALID, as the TS did.
  Here that happens inside the test's own transaction, which the `session` fixture rolls back.
- The rejection is asserted the way the application keys on it (jamkningIssueFromDbError): SQLSTATE 23514, the
  constraint name, and Postgres' message.
"""

import asyncio
from collections.abc import Iterator
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from api.tests.fixtures.pg import Refusal, insert_company, insert_company_member, insert_user, refused, scalar
from api.tests.fixtures.scratch import asyncpg_dsn, scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSTRAINT = "employees_jamkning_dates_check"
MESSAGE = f'new row for relation "employees" violates check constraint "{CONSTRAINT}"'

INSERT_EMPLOYEE = """
  INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4,
                         employment_start, jamkning_percentage, jamkning_valid_from, jamkning_valid_to)
  VALUES ($1, $2, $3, 'Test', 'Testsson', $4, '0000', '2026-01-01', $5, $6, $7)
"""

type Jamkning = tuple[int | None, str | None, str | None]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "jamkning") as url:
    yield url


def _date(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


async def _seed_company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return user_id, company_id


async def _insert_employee(session: AsyncSession, seed: tuple[UUID, UUID], jamkning: Jamkning) -> UUID:
  employee_id = uuid4()
  percentage, valid_from, valid_to = jamkning
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4,
                             employment_start, jamkning_percentage, jamkning_valid_from, jamkning_valid_to)
      VALUES (:id, :c, :u, 'Test', 'Testsson', :p, '0000', '2026-01-01', :pct, :from, :to)
    """),
    # personnummer is unique per company; the ciphertext is never decrypted here.
    {"id": employee_id, "c": seed[1], "u": seed[0], "p": f"enc-{employee_id}", "pct": percentage, "from": _date(valid_from), "to": _date(valid_to)},
  )
  return employee_id


async def _insert_legacy_incomplete_employee(session: AsyncSession, seed: tuple[UUID, UUID]) -> UUID:
  """A row stored before the constraint existed: percentage set, valid_to missing. The constraint is dropped for this
  one insert and re-added NOT VALID from its own catalog definition."""
  definition = await scalar(
    session, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n AND conrelid = 'public.employees'::regclass", n=CONSTRAINT
  )
  assert definition, f"{CONSTRAINT} is missing: did the migration apply?"
  await session.execute(text(f"ALTER TABLE employees DROP CONSTRAINT {CONSTRAINT}"))
  employee_id = await _insert_employee(session, seed, (15, "2026-01-01", None))
  not_valid = definition if "NOT VALID" in definition else f"{definition} NOT VALID"
  await session.execute(text(f"ALTER TABLE employees ADD CONSTRAINT {CONSTRAINT} {not_valid}"))
  return employee_id


async def _read(session: AsyncSession, employee_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("""
        SELECT first_name, jamkning_percentage,
               to_char(jamkning_valid_from, 'YYYY-MM-DD') AS valid_from, to_char(jamkning_valid_to, 'YYYY-MM-DD') AS valid_to
          FROM employees WHERE id = :id
      """),
      {"id": employee_id},
    )
  ).one()
  return {"first_name": row[0], "percentage": None if row[1] is None else int(row[1]), "from": row[2], "to": row[3]}


def _jamkning(percentage: int | None, valid_from: str | None, valid_to: str | None) -> dict[str, Any]:
  return {"percentage": percentage, "from": valid_from, "to": valid_to}


def _subset(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
  return {key: actual[key] for key in expected} == expected


def _expect_constraint_rejection(refusal: Refusal) -> None:
  assert refusal.sqlstate == "23514"
  assert refusal.constraint == CONSTRAINT
  assert refusal.message.splitlines()[0] == MESSAGE


class TestConstraintShape:
  async def test_is_a_check_on_employees_added_not_valid_commented(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT c.contype::text, c.convalidated, pg_get_constraintdef(c.oid) AS def, obj_description(c.oid, 'pg_constraint') AS comment
            FROM pg_constraint c
           WHERE c.conname = :n AND c.conrelid = 'public.employees'::regclass
        """),
        {"n": CONSTRAINT},
      )
    ).all()
    assert len(rows) == 1
    contype, convalidated, definition, comment = rows[0]
    assert contype == "c"
    assert convalidated is False
    assert "NOT VALID" in definition
    assert "jamkning_valid_to >= jamkning_valid_from" in definition
    assert "#2256" in comment


class TestInsert:
  @pytest.mark.parametrize(
    "jamkning",
    [
      pytest.param((20, "2026-01-01", None), id="rejects a percentage without an end date (#2058 shape)"),
      pytest.param((20, None, "2026-12-31"), id="rejects a percentage without a start date"),
      pytest.param((20, "2026-06-01", "2026-01-31"), id="rejects an end date before the start date"),
      pytest.param((None, "2026-06-01", "2026-01-31"), id="rejects an inverted window even without a percentage"),
    ],
  )
  async def test_rejects(self, session: AsyncSession, jamkning: Jamkning) -> None:
    seed = await _seed_company(session)
    async with refused(session) as refusal:
      await _insert_employee(session, seed, jamkning)
    _expect_constraint_rejection(refusal)

  async def test_accepts_a_percentage_with_both_dates(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-01-01", "2026-12-31"))
    assert _subset(await _read(session, employee_id), _jamkning(20, "2026-01-01", "2026-12-31"))

  async def test_accepts_a_one_day_window(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-03-25", "2026-03-25"))
    assert _subset(await _read(session, employee_id), _jamkning(20, "2026-03-25", "2026-03-25"))

  async def test_accepts_no_beslut_at_all_with_or_without_stray_dates(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    await _insert_employee(session, seed, (None, None, None))
    employee_id = await _insert_employee(session, seed, (None, "2026-01-01", None))
    assert _subset(await _read(session, employee_id), _jamkning(None, "2026-01-01", None))


class TestUpdate:
  async def test_rejects_nulling_the_end_date_while_the_percentage_stays_set(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-01-01", "2026-12-31"))
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET jamkning_valid_to = NULL WHERE id = :id"), {"id": employee_id})
    _expect_constraint_rejection(refusal)
    assert _subset(await _read(session, employee_id), _jamkning(20, "2026-01-01", "2026-12-31"))

  async def test_rejects_setting_a_percentage_on_a_row_that_has_no_dates(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (None, None, None))
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET jamkning_percentage = 20 WHERE id = :id"), {"id": employee_id})
    _expect_constraint_rejection(refusal)
    assert (await _read(session, employee_id))["percentage"] is None

  async def test_rejects_an_end_date_before_the_stored_start_date(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-06-01", "2026-12-31"))
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET jamkning_valid_to = '2026-01-31' WHERE id = :id"), {"id": employee_id})
    _expect_constraint_rejection(refusal)

  async def test_accepts_clearing_the_percentage_together_with_the_dates(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-01-01", "2026-12-31"))
    await session.execute(
      text("UPDATE employees SET jamkning_percentage = NULL, jamkning_valid_from = NULL, jamkning_valid_to = NULL WHERE id = :id"), {"id": employee_id}
    )
    assert _subset(await _read(session, employee_id), _jamkning(None, None, None))

  async def test_accepts_clearing_only_the_percentage_a_null_percentage_frees_the_dates(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-01-01", "2026-12-31"))
    await session.execute(text("UPDATE employees SET jamkning_percentage = NULL WHERE id = :id"), {"id": employee_id})
    assert _subset(await _read(session, employee_id), _jamkning(None, "2026-01-01", "2026-12-31"))

  async def test_accepts_replacing_a_complete_beslut_with_another_complete_beslut(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_employee(session, seed, (20, "2026-01-01", "2026-06-30"))
    await session.execute(
      text("""
        UPDATE employees SET jamkning_percentage = 25, jamkning_valid_from = '2026-07-01', jamkning_valid_to = '2026-12-31'
         WHERE id = :id
      """),
      {"id": employee_id},
    )
    assert _subset(await _read(session, employee_id), _jamkning(25, "2026-07-01", "2026-12-31"))


class TestConcurrentPatchRace:
  async def test_b_blocks_on_a_row_lock_then_re_evaluates_against_a_committed_row_and_fails(self, scratch_url: str) -> None:
    dsn = asyncpg_dsn(scratch_url)
    seed_conn, a, b = await asyncpg.connect(dsn), await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
      user_id, company_id, employee_id = uuid4(), uuid4(), uuid4()
      async with seed_conn.transaction():
        await seed_conn.execute("INSERT INTO users (id, auth0_sub, email) VALUES ($1, $2, $3)", user_id, f"auth0|{user_id}", f"pg-real-{user_id}@test.invalid")
        await seed_conn.execute("INSERT INTO companies (id, name, entity_type, created_by) VALUES ($1, 'Test AB', 'aktiebolag', $2)", company_id, user_id)
        await seed_conn.execute("INSERT INTO company_members (company_id, user_id, role) VALUES ($1, $2, 'owner')", company_id, user_id)
        await seed_conn.execute(INSERT_EMPLOYEE, employee_id, company_id, user_id, f"enc-{employee_id}", None, None, None)

      # Both handlers validated the empty row (B's { jamkning_valid_to: null } is a no-op against it) and now issue
      # their unconditional updates.
      a_tx, b_tx = a.transaction(), b.transaction()
      await a_tx.start()
      await a.execute(
        "UPDATE employees SET jamkning_percentage = 20, jamkning_valid_from = '2026-01-01', jamkning_valid_to = '2026-12-31' WHERE id = $1", employee_id
      )
      await b_tx.start()
      # Blocks on A's row lock; READ COMMITTED re-reads the row after A commits, so the constraint is checked against
      # A's beslut with valid_to nulled.
      b_update = asyncio.ensure_future(b.execute("UPDATE employees SET jamkning_valid_to = NULL WHERE id = $1", employee_id))
      await asyncio.sleep(0.1)
      assert not b_update.done()
      await a_tx.commit()

      with pytest.raises(asyncpg.CheckViolationError) as raised:
        await b_update
      assert raised.value.sqlstate == "23514"
      assert raised.value.constraint_name == CONSTRAINT
      assert raised.value.message == MESSAGE
      await b_tx.rollback()

      row = await seed_conn.fetchrow(
        """SELECT jamkning_percentage, to_char(jamkning_valid_from, 'YYYY-MM-DD') AS f, to_char(jamkning_valid_to, 'YYYY-MM-DD') AS t
             FROM employees WHERE id = $1""",
        employee_id,
      )
      assert row is not None
      assert (int(row[0]), row[1], row[2]) == (20, "2026-01-01", "2026-12-31")
    finally:
      for conn in (seed_conn, a, b):
        conn.terminate()


class TestLegacyIncompleteRows:
  async def test_seeds_one_by_dropping_and_re_adding_the_constraint_not_valid(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_legacy_incomplete_employee(session, seed)
    assert _subset(await _read(session, employee_id), _jamkning(15, "2026-01-01", None))
    validated = (
      await session.execute(text("SELECT convalidated FROM pg_constraint WHERE conname = :n AND conrelid = 'public.employees'::regclass"), {"n": CONSTRAINT})
    ).all()
    assert [row[0] for row in validated] == [False]

  async def test_is_refused_on_an_unrelated_edit_until_the_beslut_is_completed_or_cleared(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_legacy_incomplete_employee(session, seed)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET first_name = 'Ny' WHERE id = :id"), {"id": employee_id})
    _expect_constraint_rejection(refusal)
    assert await _read(session, employee_id) == {"first_name": "Test", **_jamkning(15, "2026-01-01", None)}

  async def test_is_refused_on_deactivation_too_the_2697_shape(self, session: AsyncSession) -> None:
    # The employee detail page's "Inaktivera" is this statement. The row stays active, and the application must say why
    # rather than answer 404.
    seed = await _seed_company(session)
    employee_id = await _insert_legacy_incomplete_employee(session, seed)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET is_active = false WHERE id = :id"), {"id": employee_id})
    _expect_constraint_rejection(refusal)
    assert await scalar(session, "SELECT is_active FROM employees WHERE id = :id", id=employee_id) is True

  async def test_can_be_completed_by_supplying_the_missing_end_date_and_is_then_freely_editable(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_legacy_incomplete_employee(session, seed)
    await session.execute(text("UPDATE employees SET first_name = 'Ny', jamkning_valid_to = '2026-12-31' WHERE id = :id"), {"id": employee_id})
    assert await _read(session, employee_id) == {"first_name": "Ny", **_jamkning(15, "2026-01-01", "2026-12-31")}

  async def test_can_be_cleared_by_nulling_the_percentage(self, session: AsyncSession) -> None:
    seed = await _seed_company(session)
    employee_id = await _insert_legacy_incomplete_employee(session, seed)
    await session.execute(text("UPDATE employees SET jamkning_percentage = NULL WHERE id = :id"), {"id": employee_id})
    assert _subset(await _read(session, employee_id), _jamkning(None, "2026-01-01", None))
    await session.execute(text("UPDATE employees SET first_name = 'Ny' WHERE id = :id"), {"id": employee_id})
    assert (await _read(session, employee_id))["first_name"] == "Ny"
