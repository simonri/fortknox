"""Port of tests/pg/sie-repair-race.pg.test.ts: staging a repair and matching a bank row to one of its verifikat exclude
each other, whichever comes first. Two real transactions, on a scratch database with the seed committed."""

from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.common.db.postgres import create_async_engine
from api.tests.fixtures.pg import refused
from api.tests.fixtures.scratch import scratch_database
from api.tests.import_export.sie_duplicates import match, seed_duplicates, stage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

BUSY = "55P03"


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "sie_repair_race") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_sie_repair_race", pool_size=2, pool_recycle=-1)
  try:
    yield eng
  finally:
    await eng.dispose()


async def test_serializes_stage_and_legacy_matching_before_either_checks_its_target(engine: AsyncEngine) -> None:
  async with AsyncSession(engine, expire_on_commit=False) as a, AsyncSession(engine, expire_on_commit=False) as b:
    found = await seed_duplicates(a)
    await a.commit()

    # The stage holds the year but is not committed, so the match cannot see the job: it must fail on the row lock.
    await stage(a, found)
    async with refused(b) as refusal:
      await match(b, found, found.reverse)
    assert refusal.sqlstate == BUSY
    await b.rollback()
    await a.rollback()

    # The other order: the match holds the year until it commits.
    await match(b, found, found.reverse)
    await a.execute(text("SET LOCAL lock_timeout = '150ms'"))
    with pytest.raises(RpcError) as busy:
      await stage(a, found)
    assert busy.value.code == BUSY
    await a.rollback()
    await b.rollback()
