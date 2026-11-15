"""Port of tests/pg/inbox-rate-limit.pg.test.ts: the smoke test of check_and_increment_inbox_quota (migration
20260512083644), now api.rate_limit.inbox.check_and_increment_inbox_quota (platform, python_service).

Locks in:
- Two atomic upsert windows (minute + day) with a serialized counter increment.
- Successful calls return ok=True.
- Minute-cap rejection returns ok=False + scope='minute' + retry_after_sec; day-cap rejection scope='day'.
- Decrement-on-rejection: a denied call does not permanently consume budget. Both rejections roll back the minute
  counter; the day rejection also rolls back the day counter it just incremented.

Accounted called the RPC on the bare pool (no JWT): the trusted server path, here an empty DBContext. The quota's
own sessions run on the test connection (`own_sessions`), so they see the seeded rows. The updated_at case needs two
transactions that really commit (now() is the transaction's start, so inside the test's one transaction it never
moves): it runs against a scratch database of this module's own.
"""

import asyncio
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from api.common.db import DBContext
from api.rate_limit import inbox
from api.tests.fixtures.pg import seed_company
from api.tests.fixtures.scratch import asyncpg_dsn, scratch_database
from api.tests.platform.test_rate_limits import own_sessions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio


async def call_quota(session: AsyncSession, company_id: UUID, minute_max: int, day_max: int) -> dict[str, Any]:
  return await inbox.check_and_increment_inbox_quota(own_sessions(session), company_id, minute_max, day_max, ctx=DBContext())


async def get_counters(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  rows = await session.execute(text("SELECT window_kind, count FROM inbox_rate_counters WHERE company_id = :c"), {"c": company_id})
  counters = {"minute": 0, "day": 0}
  for kind, count in rows:
    counters[kind] = count
  return counters


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "inbox_quota") as url:
    yield url


class TestCheckAndIncrementInboxQuota:
  async def test_returns_ok_true_and_increments_both_windows_on_a_successful_call(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id

    result = await call_quota(session, company_id, 30, 500)
    assert result["ok"] is True
    assert "scope" not in result

    assert await get_counters(session, company_id) == {"minute": 1, "day": 1}

  async def test_increments_to_the_cap_on_the_boundary_call_then_rejects_the_next_one(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    minute_max = 3

    # Three successful calls take us to count=3 (exactly at the cap).
    for _ in range(minute_max):
      assert (await call_quota(session, company_id, minute_max, 1000))["ok"] is True
    assert (await get_counters(session, company_id))["minute"] == minute_max

    # The 4th call exceeds the cap.
    denied = await call_quota(session, company_id, minute_max, 1000)
    assert denied["ok"] is False
    assert denied["scope"] == "minute"
    assert denied["retry_after_sec"] == 60

    # The rejected call must NOT have permanently consumed budget.
    assert (await get_counters(session, company_id))["minute"] == minute_max

  async def test_rejects_with_scope_day_when_the_minute_cap_is_generous_but_the_day_cap_is_hit(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    day_max = 2

    for _ in range(day_max):
      assert (await call_quota(session, company_id, 1000, day_max))["ok"] is True
    assert await get_counters(session, company_id) == {"minute": day_max, "day": day_max}

    denied = await call_quota(session, company_id, 1000, day_max)
    assert denied["ok"] is False
    assert denied["scope"] == "day"
    assert denied["retry_after_sec"] == 3600

    # Both counters roll back: the day cap was checked AFTER the minute counter was incremented for this call.
    assert await get_counters(session, company_id) == {"minute": day_max, "day": day_max}

  async def test_isolates_counters_per_company(self, session: AsyncSession) -> None:
    company_a = (await seed_company(session)).company_id
    company_b = (await seed_company(session)).company_id

    await call_quota(session, company_a, 30, 500)
    await call_quota(session, company_a, 30, 500)
    await call_quota(session, company_b, 30, 500)

    assert (await get_counters(session, company_a))["minute"] == 2
    assert (await get_counters(session, company_b))["minute"] == 1

  async def test_updated_at_trigger_fires_on_counter_updates(self, scratch_url: str) -> None:
    company_id, user_id = uuid4(), uuid4()
    conn = await asyncpg.connect(asyncpg_dsn(scratch_url))
    engine = create_async_engine(scratch_url)
    try:
      await conn.execute("INSERT INTO users (id, auth0_sub, email) VALUES ($1, $2, $3)", user_id, f"auth0|{user_id}", f"pg-real-{user_id}@test.invalid")
      await conn.execute("INSERT INTO companies (id, name, entity_type, created_by) VALUES ($1, 'Test AB', 'aktiebolag', $2)", company_id, user_id)
      sessions = async_sessionmaker(engine, expire_on_commit=False)

      async def minute_updated_at() -> datetime:
        return await conn.fetchval("SELECT updated_at FROM inbox_rate_counters WHERE company_id = $1 AND window_kind = 'minute'", company_id)

      await inbox.check_and_increment_inbox_quota(sessions, company_id, 30, 500, ctx=DBContext())
      first = await minute_updated_at()

      # The second call takes the ON CONFLICT DO UPDATE path. Sleep so the timestamp delta is observable.
      await asyncio.sleep(0.01)
      await inbox.check_and_increment_inbox_quota(sessions, company_id, 30, 500, ctx=DBContext())

      assert await minute_updated_at() > first
    finally:
      await engine.dispose()
      await conn.close()
