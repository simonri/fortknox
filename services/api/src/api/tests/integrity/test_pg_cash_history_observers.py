"""Port of tests/pg/cash-history-observers.pg.test.ts: the cash-history observers (lock_cash_history_for_journal_line and
the other observe_cash_account_company callers, all kept in SQL) take a shared company lock that the exclusive repair
lock (lock_cash_account_company) refuses or waits for, and keep same-voucher line, posting and bank-anchor writes
coordinated.

The coordination cases need two transactions that really overlap and commit, which the rolled-back `session` fixture
cannot give. They run on two raw connections to a scratch database copied from the migrated template for this module
and dropped after it (committed rows, including posted entries the integrity triggers keep, never reach the worker's
database). A third connection watches pg_blocking_pids, as Accounted's pool did.

The authorization cases run in the ordinary session; withUserContext is as_user (app.user_id). The nonexistent-company
case keeps its P0002 assertion; its half asserting that `anon` has no EXECUTE is dropped under PLAN 4.1 step 4 (no
anon role).

The manifest counts 7 cases for this file (it.each<Writer>(...) is not matched by its counter); there are 9.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

import asyncpg
import pytest
import pytest_asyncio
from api.tests.fixtures.database import _create_from_template, _url, get_database_url
from api.tests.fixtures.pg import as_user, refused, seed_company
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Writer = Literal["line", "posting", "anchor"]
WRITERS: tuple[Writer, ...] = ("line", "posting", "anchor")


@pytest.fixture(scope="module")
def scratch_dsn(worker_id: str) -> Iterator[str]:
  """A database of this module's own, copied from the migrated template, for transactions that commit."""
  name = get_database_url(worker_id).rsplit("/", 1)[1] + "_cash_observers"
  asyncio.run(_create_from_template(name))
  yield _url(name, "asyncpg").replace("postgresql+asyncpg://", "postgresql://")
  admin = create_engine(_url("postgres", "psycopg2"), isolation_level="AUTOCOMMIT")
  try:
    with admin.connect() as conn:
      conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
  finally:
    admin.dispose()


@dataclass(frozen=True, slots=True)
class Company:
  user_id: UUID
  company_id: UUID


@pytest_asyncio.fixture
async def connect(scratch_dsn: str) -> AsyncIterator[Callable[[], Awaitable[asyncpg.Connection]]]:
  opened: list[asyncpg.Connection] = []

  async def _connect() -> asyncpg.Connection:
    conn = await asyncpg.connect(scratch_dsn)
    opened.append(conn)
    return conn

  yield _connect
  for conn in opened:
    conn.terminate()


async def fixture(conn: asyncpg.Connection) -> tuple[Company, UUID]:
  """seedCompany() and a draft entry with two balanced lines, committed."""
  user_id, company_id, period_id, entry_id = uuid4(), uuid4(), uuid4(), uuid4()
  async with conn.transaction():
    await conn.execute("INSERT INTO users (id, auth0_sub, email) VALUES ($1, $2, $3)", user_id, f"auth0|{user_id}", f"pg-real-{user_id}@test.invalid")
    await conn.execute("INSERT INTO companies (id, name, entity_type, created_by) VALUES ($1, 'Test AB', 'aktiebolag', $2)", company_id, user_id)
    await conn.execute("INSERT INTO company_members (company_id, user_id, role) VALUES ($1, $2, 'owner')", company_id, user_id)
    await conn.execute(
      """INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed)
         VALUES ($1, $2, $3, '2026', '2026-01-01', '2026-12-31', false)""",
      period_id,
      user_id,
      company_id,
    )
    await conn.execute(
      """INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                      description, source_type, status)
         VALUES ($1, $2, $3, $4, 1, 'A', '2026-06-01', 'Test entry', 'manual', 'draft')""",
      entry_id,
      user_id,
      company_id,
      period_id,
    )
    await conn.execute(
      """INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
         VALUES ($1, '1930', 100, 0), ($1, '3001', 0, 100)""",
      entry_id,
    )
  return Company(user_id, company_id), entry_id


async def write(conn: asyncpg.Connection, company: Company, entry: UUID, kind: Writer) -> Any:
  if kind == "line":
    return await conn.execute(
      "UPDATE journal_entry_lines SET line_description = 'Observed edit' WHERE journal_entry_id = $1 AND account_number = '1930'", entry
    )
  if kind == "posting":
    return await conn.execute("UPDATE journal_entries SET status = 'posted' WHERE id = $1", entry)
  return await conn.execute(
    """INSERT INTO transactions (company_id, user_id, date, amount, description, journal_entry_id)
       VALUES ($1, $2, '2026-06-01', 100, 'Synthetic observed match', $3)""",
    company.company_id,
    company.user_id,
    entry,
  )


async def begin(*conns: asyncpg.Connection) -> None:
  for conn in conns:
    await conn.execute("BEGIN")
    await conn.execute("SET LOCAL lock_timeout = '3s'")


async def rollback(*conns: asyncpg.Connection) -> None:
  for conn in conns:
    await conn.execute("ROLLBACK")


async def wait_for_block(watcher: asyncpg.Connection, pid: int, blocker: int) -> None:
  for _ in range(100):
    if await watcher.fetchval("SELECT $2::int = ANY(pg_blocking_pids($1))", pid, blocker):
      return
    await asyncio.sleep(0.01)
  raise AssertionError("Expected repair to wait for the history writer")


def _busy(raised: pytest.ExceptionInfo[asyncpg.PostgresError]) -> tuple[str | None, str]:
  return raised.value.sqlstate, str(raised.value)


class TestCashHistoryObserversRetainExclusiveRepairCoordination:
  @pytest.mark.parametrize("kind", WRITERS)
  async def test_refuses_writer_immediately_when_repair_owns_the_company(self, connect: Any, kind: Writer) -> None:
    seed = await connect()
    company, entry = await fixture(seed)
    repair, writer = await connect(), await connect()
    await begin(repair, writer)
    try:
      await repair.execute("SELECT lock_cash_account_company($1)", company.company_id)
      # The writer already owns its journal row: waiting here would invert the company-first repair protocol.
      await writer.execute("SELECT id FROM journal_entries WHERE id = $1 FOR UPDATE", entry)
      with pytest.raises(asyncpg.PostgresError) as raised:
        await write(writer, company, entry, kind)
      assert _busy(raised) == ("PT409", "CASH_ACCOUNT_OPERATION_BUSY")
    finally:
      await rollback(repair, writer)

  @pytest.mark.parametrize("kind", WRITERS)
  async def test_makes_repair_wait_for_an_existing_writer(self, connect: Any, kind: Writer) -> None:
    seed = await connect()
    company, entry = await fixture(seed)
    writer, repair = await connect(), await connect()
    await begin(writer, repair)
    try:
      await write(writer, company, entry, kind)
      writer_pid = await writer.fetchval("SELECT pg_backend_pid()")
      repair_pid = await repair.fetchval("SELECT pg_backend_pid()")
      pending = asyncio.ensure_future(repair.execute("SELECT lock_cash_account_company($1)", company.company_id))
      try:
        await wait_for_block(seed, repair_pid, writer_pid)
      finally:
        await writer.execute("COMMIT")
        await pending
      status = await repair.fetchval("SELECT status FROM journal_entries WHERE id = $1", entry)
      assert status == ("posted" if kind == "posting" else "draft")
    finally:
      await repair.execute("ROLLBACK")

  async def test_allows_two_bank_anchors_to_observe_the_same_unchanged_voucher(self, connect: Any) -> None:
    seed = await connect()
    company, entry = await fixture(seed)
    a, b = await connect(), await connect()
    await begin(a, b)
    try:
      await write(a, company, entry, "anchor")
      await write(b, company, entry, "anchor")
    finally:
      await rollback(a, b)


class TestSharedCompanyObservationKeepsSameVoucherWritesCoordinated:
  @pytest.mark.parametrize("order", ["line-first", "anchor-first"])
  async def test_refuses_a_conflicting_line_anchor_operation(self, connect: Any, order: str) -> None:
    seed = await connect()
    company, entry = await fixture(seed)
    a, b = await connect(), await connect()
    await begin(a, b)
    try:
      await write(a, company, entry, "line" if order == "line-first" else "anchor")
      with pytest.raises(asyncpg.PostgresError) as raised:
        await write(b, company, entry, "anchor" if order == "line-first" else "line")
      assert _busy(raised) == ("PT409", "CASH_ACCOUNT_OPERATION_BUSY")
    finally:
      await rollback(a, b)

  async def test_refuses_a_line_edit_while_direct_posting_owns_the_journal_row(self, connect: Any) -> None:
    seed = await connect()
    company, entry = await fixture(seed)
    a, b = await connect(), await connect()
    await begin(a, b)
    try:
      await write(a, company, entry, "posting")
      with pytest.raises(asyncpg.PostgresError) as raised:
        await write(b, company, entry, "line")
      assert raised.value.sqlstate == "PT409"
    finally:
      await rollback(a, b)

  async def test_rechecks_the_latest_balanced_lines_after_waiting_for_their_editor(self, connect: Any) -> None:
    seed = await connect()
    company, entry = await fixture(seed)
    editor, poster = await connect(), await connect()
    await begin(editor, poster)
    try:
      await editor.execute("UPDATE journal_entry_lines SET account_number = '2999' WHERE journal_entry_id = $1 AND account_number = '1930'", entry)
      editor_pid = await editor.fetchval("SELECT pg_backend_pid()")
      poster_pid = await poster.fetchval("SELECT pg_backend_pid()")
      pending = asyncio.ensure_future(write(poster, company, entry, "posting"))
      try:
        await wait_for_block(seed, poster_pid, editor_pid)
      finally:
        await editor.execute("COMMIT")
        await pending
      rows = await poster.fetch("SELECT account_number FROM journal_entry_lines WHERE journal_entry_id = $1 AND debit_amount > 0", entry)
      assert [dict(r) for r in rows] == [{"account_number": "2999"}]
    finally:
      await poster.execute("ROLLBACK")


class TestCompanyObserverAuthorization:
  @pytest.mark.parametrize("role", ["owner", "admin", "member"])
  async def test_allows_an_active_member_to_observe_its_company(self, session: AsyncSession, role: str) -> None:
    company = await seed_company(session)
    await session.execute(
      text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company.company_id, "u": company.user_id}
    )
    async with as_user(session, company.user_id):
      await session.execute(text("SELECT observe_cash_account_company(:c)"), {"c": company.company_id})

  @pytest.mark.parametrize("kind", ["viewer", "other-company"])
  async def test_denies_access(self, session: AsyncSession, kind: str) -> None:
    company = await seed_company(session)
    if kind == "viewer":
      await session.execute(
        text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company.company_id, "u": company.user_id}
      )
    target = (await seed_company(session)).company_id if kind == "other-company" else company.company_id
    async with as_user(session, company.user_id):
      async with refused(session) as refusal:
        await session.execute(text("SELECT observe_cash_account_company(:c)"), {"c": target})
    assert refusal.sqlstate == "42501"

  async def test_reports_a_nonexistent_company_to_the_backend(self, session: AsyncSession) -> None:
    async with refused(session) as refusal:
      await session.execute(text("SELECT observe_cash_account_company(:c)"), {"c": uuid4()})
    assert refusal.sqlstate == "P0002"
