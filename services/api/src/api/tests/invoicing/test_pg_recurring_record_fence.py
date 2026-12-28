"""Port of tests/pg/recurring-record-fence.pg.test.ts (4 cases): the recurring run records its invoice on the schedule and,
when that write answers an error, holds the schedule before removing the draft (api.invoices.recurring_schedule_run and
recurring_schedule_claim).

An error answer does not prove the record failed: the UPDATE can still be on its way. Without the hold, the draft was
removed while that UPDATE was queued; the UPDATE committed after (run date, period and count moved on), the delete then
cleared last_invoice_id, and the period was never billed.

Pinned here with the port's own statements on two real connections, in both orders: the record (update_schedule gated on the
claim, moving last_run_at on to a token of its own) and the hold (hold_recurring_schedule_run). Whichever commits first wins
and the other matches no row, so the draft is removed only when the record can no longer land. The hold, not the claim, is
what the run gives back after the removal: until then the schedule stays held, whatever happens to the run.

And the record against "Skapa faktura nu" (accounted#211): a claim from the claim token, read while the cron held the
schedule, matches nothing once the record has landed. When the record kept the claim token, that claim still matched and
billed the period a second time.

Each statement commits on its own, so the first writer's commit is held back (`Turn`) until the second is waiting for its row
lock. It runs on a scratch database: the transactions really commit.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.invoices.recurring_schedule_claim import (
  RunSessions,
  claim_recurring_schedule_run,
  held_warning,
  hold_recurring_schedule_run,
  release_recurring_schedule_run,
  update_schedule,
)
from api.tests.assets.test_pg_asset_depreciation_atomic import backend_pid, guarded, wait_until_blocked_on_lock
from api.tests.fixtures.pg import scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

CLAIM_TS = datetime(2026, 7, 6, 6, 30, 0, 0, tzinfo=UTC)
RECORD_TS = datetime(2026, 7, 6, 6, 30, 0, 1000, tzinfo=UTC)
HOLD_TS = datetime(2026, 7, 6, 6, 30, 0, 2000, tzinfo=UTC)
RUN_NOW_TS = datetime(2026, 7, 6, 6, 30, 5, tzinfo=UTC)
PRIOR_RUN = datetime(2026, 6, 6, 6, 30, tzinfo=UTC)
HELD_WARNING = (
  "Körningen 2026-07-06 avbröts: connection reset. Kontrollera om en faktura skapades för perioden. "
  + 'Om ingen skapades: använd "Skapa faktura nu". '
  + "Om en skapades: se till att schemats periodstart (om den är ifylld) ligger efter fakturans period, "
  + "och pausa och aktivera sedan schemat. "
  + "Har schemat inte flyttats till nästa körning väntar det tills du har gjort något av detta."
)
GIVEN_BACK_WARNING = "Körningen 2026-07-06 misslyckades: connection reset. Nytt försök görs automatiskt varje timme idag."

NOT_RUN = {"next_run_date": "2026-07-06", "period_start": "2026-07-01", "generated_count": 4}
RECORDED = {"next_run_date": "2026-08-06", "period_start": "2026-08-01", "generated_count": 5, "last_run_at": RECORD_TS}

type Write = Callable[[RunSessions], Awaitable[Any]]


class Turn(AsyncSession):
  """A session whose commit says its statement has applied, then waits for its turn."""

  applied: asyncio.Event
  go: asyncio.Event

  async def commit(self) -> None:
    self.applied.set()
    await self.go.wait()
    await super().commit()


@dataclass(frozen=True)
class World:
  engine: AsyncEngine
  # The schedule as the cron holds it: last_run_at is its claim.
  schedule: dict[str, Any]

  @asynccontextmanager
  async def sessions(self) -> AsyncIterator[AsyncSession]:
    async with AsyncSession(self.engine, expire_on_commit=False) as session:
      yield session

  # The record as the run writes it: the next run and period and a token of its own, gated on this run's claim.
  async def record(self, sessions: RunSessions) -> bool:
    fields = {"next_run_date": date(2026, 8, 6), "period_start": date(2026, 8, 1), "generated_count": 5, "last_run_at": RECORD_TS}
    return await update_schedule(sessions, self.schedule, fields, gate={"last_run_at": CLAIM_TS})

  async def hold(self, sessions: RunSessions) -> str:
    return await hold_recurring_schedule_run(sessions, self.schedule, CLAIM_TS, HOLD_TS, held_warning("2026-07-06", "connection reset"))

  async def run_now_claim(self, sessions: RunSessions) -> bool:
    """ "Skapa faktura nu" claiming from the claim token it read while the cron held the schedule."""
    return await claim_recurring_schedule_run(sessions, self.schedule, RUN_NOW_TS)

  async def release(self) -> bool:
    """The release after the draft is confirmed gone: the run back, only from the hold."""
    prior = {**self.schedule, "last_run_at": PRIOR_RUN}
    return await release_recurring_schedule_run(self.sessions, prior, HOLD_TS, {"last_run_warning": GIVEN_BACK_WARNING})

  async def in_order(self, first: Write, second: Write) -> tuple[Any, Any]:
    """`first` applies, `second` queues behind its row lock, `first` commits: what each answers."""
    applied, go = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def held() -> AsyncIterator[AsyncSession]:
      async with Turn(self.engine, expire_on_commit=False) as session:
        session.applied, session.go = applied, go
        yield session

    pids: asyncio.Queue[int] = asyncio.Queue()

    @asynccontextmanager
    async def queued() -> AsyncIterator[AsyncSession]:
      async with self.sessions() as session:
        await guarded(session)
        pids.put_nowait(await backend_pid(session))
        yield session

    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
      winner = tasks.create_task(_answer(first(held)))
      await applied.wait()
      loser = tasks.create_task(_answer(second(queued)))
      await wait_until_blocked_on_lock(self.engine, await pids.get())
      go.set()
    return winner.result(), loser.result()

  async def state(self) -> dict[str, Any]:
    async with self.sessions() as session:
      row = await session.execute(
        text("""
          SELECT next_run_date::text AS next_run_date, period_start::text AS period_start, generated_count, last_run_at, last_run_warning
            FROM recurring_invoice_schedules WHERE id = :id
        """),
        {"id": self.schedule["id"]},
      )
      return dict(row.mappings().one())


async def _answer(write: Awaitable[Any]) -> Any:
  return await write


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "recurring_fence") as url:
    yield url


@pytest_asyncio.fixture
async def world(scratch_url: str) -> AsyncIterator[World]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_recurring_record_fence", pool_size=4, pool_recycle=-1)
  try:
    async with AsyncSession(engine, expire_on_commit=False) as session:
      s = await seed_company(session)
      owner = {"c": s.company_id, "u": s.user_id}
      customer: UUID = await scalar(
        session, "INSERT INTO customers (company_id, user_id, name, customer_type) VALUES (:c, :u, 'Kund AB', 'swedish_business') RETURNING id", **owner
      )
      schedule: UUID = await scalar(
        session,
        """
        INSERT INTO recurring_invoice_schedules
          (company_id, user_id, customer_id, name, day_of_month, next_run_date, period_start, last_run_at, generated_count)
        VALUES (:c, :u, :cu, 'Retainer', 6, '2026-07-06', '2026-07-01', :claim, 4) RETURNING id
        """,
        **owner,
        cu=customer,
        claim=CLAIM_TS,
      )
      await session.commit()
    yield World(engine, {"id": schedule, "company_id": s.company_id, "last_run_at": CLAIM_TS})
  finally:
    await engine.dispose()


class TestTheRecurringRecordAndItsHoldOnOneSchedule:
  async def test_the_record_commits_first_the_hold_matches_nothing_so_the_draft_is_kept(self, world: World) -> None:
    assert await world.in_order(world.record, world.hold) == (True, "moved")
    # Recorded under the record's own token: no retry today, no period billed twice.
    assert await world.state() == {**RECORDED, "last_run_warning": None}

  async def test_the_hold_commits_first_the_queued_record_matches_nothing_the_schedule_stays_held_until_the_release(self, world: World) -> None:
    assert await world.in_order(world.hold, world.record) == ("held", False)
    # Held, with the warning a person reads, should the run stop here (before or after the draft is removed): no run claims
    # it until a release.
    assert await world.state() == {**NOT_RUN, "last_run_at": HOLD_TS, "last_run_warning": HELD_WARNING}

    # The draft confirmed gone, the run is given back from the hold; the record, still gated on the claim, can never land
    # after that either.
    assert await world.release() is True
    assert await world.record(world.sessions) is False
    assert await world.state() == {**NOT_RUN, "last_run_at": PRIOR_RUN, "last_run_warning": GIVEN_BACK_WARNING}


class TestTheRecurringRecordAndSkapaFakturaNuClaimingFromTheTokenItRead:
  async def test_the_record_commits_first_the_claim_matches_nothing_so_the_period_is_not_billed_again(self, world: World) -> None:
    assert await world.in_order(world.record, world.run_now_claim) == (True, False)
    assert await world.state() == {**RECORDED, "last_run_warning": None}

  async def test_the_claim_commits_first_the_record_matches_nothing_and_the_period_is_billed_once(self, world: World) -> None:
    assert await world.in_order(world.run_now_claim, world.record) == (True, False)
    assert await world.state() == {**NOT_RUN, "last_run_at": RUN_NOW_TS, "last_run_warning": None}
