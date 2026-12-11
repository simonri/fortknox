"""Port of tests/pg/api-key-rate-limit-retry-after.pg.test.ts: validate_and_increment_api_key's per-minute limit and
the wait (Accounted migration 20261119081500, issue #225), through its Python port api.api_keys.service.

What must hold:
  1. every answered row carries the key's rate_limit_per_minute;
  2. a limited row carries retry_after_seconds, the whole seconds left in the key's fixed one-minute window, rounded
     up and held to 1..60; a row that is not limited carries None;
  3. the limited branch counts nothing on the row and does not slide the window;
  4. the RPC keeps one definition: here it is no SQL function at all (PLAN 4.4, ported to Redis plus a DB update).

The window lives in Redis (ApiKeyWindow) and falls back to the row's rate_limit_window_start when Redis is down. The
TS cases moved the row's window start; they run here on the row window (`row_window`, Redis down), and each has a
Redis twin that moves the Redis window's expiry the same way.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.api_keys.service import api_key_window
from api.redis import create_redis
from api.tests.auth.api_key_pg import insert_api_key, validate
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNDER = {"rate_limited": False, "retry_after_seconds": None}


@pytest.fixture
def row_window(monkeypatch: pytest.MonkeyPatch) -> None:
  """Redis unreachable: the window is the row's, as in the RPC."""

  async def down(api_key_id: str) -> None:
    return None

  monkeypatch.setattr(api_key_window, "hit", down)


@pytest_asyncio.fixture
async def redis() -> AsyncIterator[Any]:
  client = create_redis("app")
  try:
    yield client
  finally:
    await client.aclose()


async def seed_key(session: AsyncSession, rpm: int) -> tuple[UUID, str]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  api_key_id, key_hash = await insert_api_key(session, user_id, company_id, name="Rate limit key", scopes=["reports:read"])
  await session.execute(text("UPDATE api_keys SET rate_limit_rpm = :rpm WHERE id = :id"), {"rpm": rpm, "id": api_key_id})
  return api_key_id, key_hash


async def answer(session: AsyncSession, key_hash: str) -> dict[str, Any]:
  rows = await validate(session, key_hash)
  assert len(rows) == 1
  row = rows[0]
  return {k: row[k] for k in ("rate_limited", "rate_limit_per_minute", "retry_after_seconds")}


async def set_window_start(session: AsyncSession, api_key_id: UUID, offset: str) -> None:
  await session.execute(
    text("UPDATE api_keys SET rate_limit_window_start = now() + CAST(CAST(:o AS text) AS interval) WHERE id = :id"), {"o": offset, "id": api_key_id}
  )


async def window_of(session: AsyncSession, api_key_id: UUID) -> tuple[int, Any]:
  row = (await session.execute(text("SELECT request_count, rate_limit_window_start FROM api_keys WHERE id = :id"), {"id": api_key_id})).one()
  return row.request_count, row.rate_limit_window_start


class TestOneDefinition:
  async def test_is_no_sql_function(self, session: AsyncSession) -> None:
    """'has exactly one signature': the RPC is a Python function (PLAN 4.4), so the database holds none of it."""
    assert await scalar(session, "SELECT count(*)::int FROM pg_proc WHERE proname = 'validate_and_increment_api_key'") == 0


class TestRowWindow:
  async def test_answers_the_limit_on_every_row_and_no_wait_while_under_it(self, session: AsyncSession, row_window: None) -> None:
    _, key_hash = await seed_key(session, 2)
    # First call opens the window, second counts inside it.
    for _ in range(2):
      assert await answer(session, key_hash) == {**UNDER, "rate_limit_per_minute": 2}

  async def test_answers_the_seconds_left_once_limited_without_counting_or_sliding(self, session: AsyncSession, row_window: None) -> None:
    api_key_id, key_hash = await seed_key(session, 2)
    await answer(session, key_hash)
    await answer(session, key_hash)
    # The window opened 45 seconds ago: about 15 seconds are left.
    await set_window_start(session, api_key_id, "-45 seconds")
    before = await window_of(session, api_key_id)

    limited = await answer(session, key_hash)
    assert limited["rate_limited"] is True
    assert limited["rate_limit_per_minute"] == 2
    assert 14 <= limited["retry_after_seconds"] <= 15

    assert await window_of(session, api_key_id) == before

  async def test_holds_the_wait_to_60_seconds_when_the_window_start_lies_ahead(self, session: AsyncSession, row_window: None) -> None:
    api_key_id, key_hash = await seed_key(session, 1)
    await answer(session, key_hash)
    await set_window_start(session, api_key_id, "5 minutes")
    limited = await answer(session, key_hash)
    assert limited["rate_limited"] is True
    assert limited["retry_after_seconds"] == 60

  async def test_opens_a_new_window_with_no_wait_once_the_old_one_has_run_out(self, session: AsyncSession, row_window: None) -> None:
    api_key_id, key_hash = await seed_key(session, 1)
    await answer(session, key_hash)
    assert (await answer(session, key_hash))["rate_limited"] is True
    await set_window_start(session, api_key_id, "-2 minutes")
    assert await answer(session, key_hash) == {**UNDER, "rate_limit_per_minute": 1}


class TestRedisWindow:
  async def test_answers_the_limit_on_every_row_and_no_wait_while_under_it(self, session: AsyncSession) -> None:
    _, key_hash = await seed_key(session, 2)
    for _ in range(2):
      assert await answer(session, key_hash) == {**UNDER, "rate_limit_per_minute": 2}

  async def test_answers_the_seconds_left_once_limited_without_counting_or_sliding(self, session: AsyncSession, redis: Any) -> None:
    api_key_id, key_hash = await seed_key(session, 2)
    await answer(session, key_hash)
    await answer(session, key_hash)
    await redis.pexpire(api_key_window.key(str(api_key_id)), 15_000)
    before = await window_of(session, api_key_id)

    limited = await answer(session, key_hash)
    assert limited["rate_limited"] is True
    assert limited["rate_limit_per_minute"] == 2
    assert 14 <= limited["retry_after_seconds"] <= 15

    assert await window_of(session, api_key_id) == before
    assert 0 < await redis.pttl(api_key_window.key(str(api_key_id))) <= 15_000

  async def test_holds_the_wait_to_60_seconds_when_the_window_outlasts_a_minute(self, session: AsyncSession, redis: Any) -> None:
    api_key_id, key_hash = await seed_key(session, 1)
    await answer(session, key_hash)
    await redis.pexpire(api_key_window.key(str(api_key_id)), 300_000)
    limited = await answer(session, key_hash)
    assert limited["rate_limited"] is True
    assert limited["retry_after_seconds"] == 60

  async def test_opens_a_new_window_with_no_wait_once_the_old_one_has_run_out(self, session: AsyncSession, redis: Any) -> None:
    api_key_id, key_hash = await seed_key(session, 1)
    await answer(session, key_hash)
    assert (await answer(session, key_hash))["rate_limited"] is True
    await redis.delete(api_key_window.key(str(api_key_id)))
    assert await answer(session, key_hash) == {**UNDER, "rate_limit_per_minute": 1}
