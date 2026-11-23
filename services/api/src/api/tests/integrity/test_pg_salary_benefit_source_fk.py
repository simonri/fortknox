"""Port of tests/pg/salary-benefit-source-fk.pg.test.ts (20260920190100_salary_line_items_source_benefit_no_action,
#2801, 7 cases): salary_line_items.source_benefit_id is NO ACTION, so Postgres refuses deleting a benefit that a payslip
line derives from instead of turning the line into an apparent manual one. All cases run.

The two race cases need transactions that really overlap and commit, so they run on raw connections to a scratch
database of this module's own (as test_pg_kontantmetod_cutoff_unique.py), with the blocked backend proven parked on a
heavyweight lock through pg_stat_activity, as the TS did.
"""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import asyncpg
import pytest
from api.tests.fixtures.pg import refused, scalar, seed_company
from api.tests.fixtures.scratch import asyncpg_dsn, scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SEED = (
  (
    """INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
       VALUES ($1, $2, $3, 'Test', 'Testsson', 'enc-payload', '0000', '2026-01-01')""",
    ("employee_id", "company_id", "user_id"),
  ),
  (
    """INSERT INTO employee_benefits (id, employee_id, company_id, user_id, benefit_type, description, monthly_value, valid_from)
       VALUES ($1, $2, $3, $4, 'car', 'Bilförmån', 3200, '2026-01-01')""",
    ("benefit_id", "employee_id", "company_id", "user_id"),
  ),
  (
    """INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
       VALUES ($1, $2, $3, 2026, 8, '2026-08-25', $4)""",
    ("run_id", "company_id", "user_id", "status"),
  ),
  (
    """INSERT INTO salary_run_employees (id, salary_run_id, employee_id, company_id, salary_type, monthly_salary, employment_degree)
       VALUES ($1, $2, $3, $4, 'monthly', 35000, 100)""",
    ("sre_id", "run_id", "employee_id", "company_id"),
  ),
)

# The row step 8d of run-calculation writes: a taxable, avgift-bearing benefit line carrying the back-link.
DERIVE_LINE = """
  INSERT INTO salary_line_items (id, salary_run_employee_id, company_id, item_type, description, quantity, amount,
                                 is_taxable, is_avgift_basis, is_vacation_basis, is_gross_deduction, is_net_deduction, source_benefit_id)
  VALUES ($1, $2, $3, 'benefit_car', 'Bilförmån', 1, 3200, true, true, false, false, false, $4)
"""

ORPHANS = "SELECT count(*) FROM salary_line_items WHERE company_id = $1 AND item_type LIKE 'benefit%' AND source_benefit_id IS NULL"


@dataclass(frozen=True, slots=True)
class Seed:
  user_id: UUID
  company_id: UUID
  employee_id: UUID
  benefit_id: UUID
  run_id: UUID
  sre_id: UUID
  status: str


def _asyncpg_to_sqlalchemy(sql: str, names: tuple[str, ...]) -> str:
  for index, name in reversed(list(enumerate(names, start=1))):
    sql = sql.replace(f"${index}", f":{name}")
  return sql


async def _seed(session: AsyncSession, status: str = "draft") -> Seed:
  seeded = await seed_company(session)
  seed = Seed(seeded.user_id, seeded.company_id, uuid4(), uuid4(), uuid4(), uuid4(), status)
  for sql, names in SEED:
    await session.execute(text(_asyncpg_to_sqlalchemy(sql, names)), {name: getattr(seed, name) for name in names})
  return seed


async def _derive_line(session: AsyncSession, seed: Seed) -> UUID:
  line_id = uuid4()
  names = ("line_id", "sre_id", "company_id", "benefit_id")
  await session.execute(
    text(_asyncpg_to_sqlalchemy(DERIVE_LINE, names)), {"line_id": line_id, "sre_id": seed.sre_id, "company_id": seed.company_id, "benefit_id": seed.benefit_id}
  )
  return line_id


async def _orphan_count(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, ORPHANS.replace("$1", ":c"), c=company_id)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "benefit_fk") as url:
    yield url


async def _seed_committed(conn: asyncpg.Connection) -> Seed:
  user_id, company_id = uuid4(), uuid4()
  seed = Seed(user_id, company_id, uuid4(), uuid4(), uuid4(), uuid4(), "draft")
  async with conn.transaction():
    await conn.execute("INSERT INTO users (id, auth0_sub, email) VALUES ($1, $2, $3)", user_id, f"auth0|{user_id}", f"pg-real-{user_id}@test.invalid")
    await conn.execute("INSERT INTO companies (id, name, entity_type, created_by) VALUES ($1, 'Test AB', 'aktiebolag', $2)", company_id, user_id)
    await conn.execute("INSERT INTO company_members (company_id, user_id, role) VALUES ($1, $2, 'owner')", company_id, user_id)
    for sql, names in SEED:
      await conn.execute(sql, *(getattr(seed, name) for name in names))
  return seed


async def _wait_until_blocked(observer: asyncpg.Connection, pid: int) -> None:
  """Return once `pid` is parked on a heavyweight lock: proof it is really blocked, not merely slow."""
  for _ in range(200):
    if await observer.fetchval("SELECT wait_event_type FROM pg_stat_activity WHERE pid = $1", pid) == "Lock":
      return
    await asyncio.sleep(0.025)
  raise AssertionError(f"backend {pid} never blocked on a lock")


async def _outcome(awaitable: object) -> dict[str, object]:
  try:
    await awaitable  # type: ignore[misc]
  except asyncpg.PostgresError as err:
    return {"ok": False, "code": err.sqlstate}
  return {"ok": True}


class TestSourceBenefitForeignKey:
  async def test_is_no_action_matching_the_recurring_lines_back_link(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT conname, confdeltype::text FROM pg_constraint
           WHERE conrelid = 'public.salary_line_items'::regclass
             AND conname IN ('salary_line_items_source_benefit_id_fkey', 'salary_line_items_source_recurring_line_id_fkey')
           ORDER BY conname
        """)
      )
    ).all()
    # 'a' = NO ACTION. 'n' (SET NULL) is the action that orphaned lines.
    assert [tuple(row) for row in rows] == [
      ("salary_line_items_source_benefit_id_fkey", "a"),
      ("salary_line_items_source_recurring_line_id_fkey", "a"),
    ]

  async def test_refuses_to_delete_a_benefit_a_payslip_line_derives_from_and_keeps_the_link(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    line_id = await _derive_line(session, seed)

    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM employee_benefits WHERE id = :id"), {"id": seed.benefit_id})
    assert refusal.sqlstate == "23503"

    assert await scalar(session, "SELECT source_benefit_id FROM salary_line_items WHERE id = :id", id=line_id) == seed.benefit_id
    assert await _orphan_count(session, seed.company_id) == 0

    # Deactivation, the module's fallback on 23503, still works.
    off = await session.execute(text("UPDATE employee_benefits SET is_active = false WHERE id = :id"), {"id": seed.benefit_id})
    assert off.rowcount == 1  # type: ignore[attr-defined]

  async def test_never_rewrites_a_line_on_a_booked_run_when_its_benefit_is_deleted(self, session: AsyncSession) -> None:
    # No immutability trigger guards salary_line_items, so under SET NULL a benefit delete silently mutated a line
    # beneath a booked verifikat.
    seed = await _seed(session, "booked")
    line_id = await _derive_line(session, seed)

    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM employee_benefits WHERE id = :id"), {"id": seed.benefit_id})
    assert refusal.sqlstate == "23503"
    assert await scalar(session, "SELECT source_benefit_id FROM salary_line_items WHERE id = :id", id=line_id) == seed.benefit_id

  async def test_still_hard_deletes_a_benefit_nothing_derives_from(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    deleted = await session.execute(text("DELETE FROM employee_benefits WHERE id = :id"), {"id": seed.benefit_id})
    assert deleted.rowcount == 1  # type: ignore[attr-defined]


class TestBenefitDeleteRacingARecalculation:
  async def test_a_delete_that_overlaps_an_uncommitted_derivation_waits_then_fails_no_orphan(self, scratch_url: str) -> None:
    # The interleaving the count-then-delete could not close: the calculation has inserted its derived line but not
    # committed; the delete starts now, so any application-side count of referencing lines would have read 0.
    dsn = asyncpg_dsn(scratch_url)
    observer, calc, deleter = await asyncpg.connect(dsn), await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
      seed = await _seed_committed(observer)
      calc_tx = calc.transaction()
      await calc_tx.start()
      line_id = uuid4()
      await calc.execute(DERIVE_LINE, line_id, seed.sre_id, seed.company_id, seed.benefit_id)  # FOR KEY SHARE on the benefit row

      pending = asyncio.ensure_future(_outcome(deleter.execute("DELETE FROM employee_benefits WHERE id = $1", seed.benefit_id)))
      await _wait_until_blocked(observer, deleter.get_server_pid())
      await calc_tx.commit()

      # Under SET NULL this resolved ok and nulled the line just committed.
      assert await pending == {"ok": False, "code": "23503"}
      assert await observer.fetchval("SELECT source_benefit_id FROM salary_line_items WHERE id = $1", line_id) == seed.benefit_id
      assert await observer.fetchval(ORPHANS, seed.company_id) == 0
    finally:
      for conn in (observer, calc, deleter):
        conn.terminate()

  async def test_a_derivation_that_overlaps_an_uncommitted_delete_waits_then_fails_no_orphan(self, scratch_url: str) -> None:
    # The mirror ordering: the delete wins. The derived insert must fail closed rather than land a line that points at
    # nothing.
    dsn = asyncpg_dsn(scratch_url)
    observer, calc, deleter = await asyncpg.connect(dsn), await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
      seed = await _seed_committed(observer)
      delete_tx = deleter.transaction()
      await delete_tx.start()
      await deleter.execute("DELETE FROM employee_benefits WHERE id = $1", seed.benefit_id)

      pending = asyncio.ensure_future(_outcome(calc.execute(DERIVE_LINE, uuid4(), seed.sre_id, seed.company_id, seed.benefit_id)))
      await _wait_until_blocked(observer, calc.get_server_pid())
      await delete_tx.commit()

      assert await pending == {"ok": False, "code": "23503"}
      assert await observer.fetchval(ORPHANS, seed.company_id) == 0
    finally:
      for conn in (observer, calc, deleter):
        conn.terminate()


class TestDeletersThatRemoveBothSides:
  async def test_a_salary_run_delete_takes_its_derived_lines_after_which_the_benefit_deletes(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    await _derive_line(session, seed)

    await session.execute(text("DELETE FROM salary_runs WHERE id = (SELECT salary_run_id FROM salary_run_employees WHERE id = :id)"), {"id": seed.sre_id})
    deleted = await session.execute(text("DELETE FROM employee_benefits WHERE id = :id"), {"id": seed.benefit_id})
    assert deleted.rowcount == 1  # type: ignore[attr-defined]
