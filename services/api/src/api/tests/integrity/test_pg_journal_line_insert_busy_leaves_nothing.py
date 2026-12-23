"""Port of tests/pg/journal-line-insert-busy-leaves-nothing.pg.test.ts (for #206): a verifikat line insert refused under
the company's busy lock leaves nothing behind, so the engine may try the same insert again.

commit_journal_entry takes the company row first and holds it until it commits. lock_cash_history_for_journal_line
observes that row with FOR SHARE NOWAIT, so a line insert of another booking of the same company is refused at once with
CASH_ACCOUNT_OPERATION_BUSY. The engine's retry (_insert_entry_lines in api.bookkeeping.engine) is only right if the
refused statement wrote no line and left the draft as it was.

Two connections that really commit, on a scratch database of this module's own; each insert is one statement in its own
transaction, as the TS ran it on the pool without BEGIN.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import journal_rpc
from api.tests.banking.pg_world import pending_refusal, rows, scratch_engine_for
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "line_insert_busy") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_line_insert_busy") as engine:
    yield engine


async def insert_two_lines(engine: AsyncEngine, entry_id: UUID) -> None:
  async with AsyncSession(engine) as session:
    await session.execute(
      text(
        "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1930', 0, 250), (:id, '5410', 250, 0)"
      ),
      {"id": entry_id},
    )
    await session.commit()


async def assert_busy(engine: AsyncEngine, entry_id: UUID) -> None:
  refused = await pending_refusal(insert_two_lines(engine, entry_id))
  assert (refused.code, refused.message) == ("PT409", "CASH_ACCOUNT_OPERATION_BUSY")


async def draft_state(engine: AsyncEngine, entry_id: UUID) -> dict[str, object]:
  async with AsyncSession(engine) as session:
    [row] = await rows(
      session,
      """
      SELECT je.status, je.voucher_number, (SELECT count(*) FROM journal_entry_lines l WHERE l.journal_entry_id = je.id) AS lines
        FROM journal_entries je WHERE je.id = :id
      """,
      id=entry_id,
    )
  return row


async def seeded(engine: AsyncEngine) -> tuple[Seeded, UUID]:
  """A company with a draft that has no lines yet."""
  async with AsyncSession(engine) as session:
    company = await seed_company(session)
    draft = await insert_draft_journal_entry(session, company)
    await session.commit()
  return company, draft


@asynccontextmanager
async def holder(engine: AsyncEngine, hold: Callable[[AsyncSession], Awaitable[object]], *, commit: bool) -> AsyncIterator[None]:
  """The block runs while another connection holds the company as `hold` leaves it; then it lets go as told."""
  async with AsyncSession(engine) as session:
    await session.execute(text("SET LOCAL lock_timeout = '3s'"))
    await hold(session)
    yield
    await (session.commit() if commit else session.rollback())


def company_lock(company: Seeded) -> Callable[[AsyncSession], Awaitable[object]]:
  return lambda session: session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": company.company_id})


EMPTY_DRAFT = {"status": "draft", "voucher_number": 0, "lines": 0}
DRAFT_WITH_LINES = {"status": "draft", "voucher_number": 0, "lines": 2}


class TestALineInsertRefusedUnderTheBusyCompanyLock:
  async def test_writes_no_line_while_another_booking_is_being_numbered_and_goes_through_once_it_is(self, scratch_engine: AsyncEngine) -> None:
    company, draft = await seeded(scratch_engine)
    async with AsyncSession(scratch_engine) as session:
      other = await insert_draft_journal_entry(session, company)
      await insert_balanced_lines(session, other)
      await session.commit()

    async with holder(scratch_engine, lambda session: journal_rpc.commit_journal_entry(session, company.company_id, other), commit=True):
      # Refused every time for as long as the commit is open, and each refusal leaves the draft exactly as it was.
      for _ in range(3):
        await assert_busy(scratch_engine, draft)
        assert await draft_state(scratch_engine, draft) == EMPTY_DRAFT

    # The other booking is numbered: the very same insert now goes through, once, with nothing doubled by the refused
    # attempts.
    await insert_two_lines(scratch_engine, draft)
    assert await draft_state(scratch_engine, draft) == DRAFT_WITH_LINES
    assert (await draft_state(scratch_engine, other))["status"] == "posted"

  async def test_rolls_back_the_whole_statement_not_only_the_row_that_met_the_lock(self, scratch_engine: AsyncEngine) -> None:
    company, draft = await seeded(scratch_engine)
    async with holder(scratch_engine, company_lock(company), commit=False):
      await assert_busy(scratch_engine, draft)

    assert await draft_state(scratch_engine, draft) == EMPTY_DRAFT
    await insert_two_lines(scratch_engine, draft)
    assert await draft_state(scratch_engine, draft) == DRAFT_WITH_LINES

  async def test_does_not_refuse_a_booking_of_another_company(self, scratch_engine: AsyncEngine) -> None:
    company, _ = await seeded(scratch_engine)
    _, draft = await seeded(scratch_engine)
    async with holder(scratch_engine, company_lock(company), commit=False):
      await insert_two_lines(scratch_engine, draft)

    assert (await draft_state(scratch_engine, draft))["lines"] == 2
