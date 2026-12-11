"""Port of tests/pg/external-call-budget.pg.test.ts: reserve_external_call and the external_call_* tables
(20261029200000_external_call_budget.sql).

Locks in:
- a reservation increments the cycle total, the purpose and (with a subject cap) the subject's day, and a refusal
  increments none of them;
- each cap (total, purpose, subject per day) refuses with its scope;
- under concurrency exactly the cap is granted, never one more;
- '_total' is not a purpose a caller may name.

The RPC is the Python service api.rate_limit.external_call_budget.reserve_external_call. 'runs for service_role and is
closed to authenticated users' keeps its service half (a trusted call, no user context); the 42501 refusals of the
RPC and the three tables to a signed-in user are EXECUTE and table grants, dropped under PLAN 4.1 step 4 (no roles or
grants in Fortknox).
"""

import asyncio
import json
from collections.abc import Iterator
from datetime import date
from uuid import uuid4

import pytest
from api.rate_limit.external_call_budget import ExternalCallBudgetError, ExternalCallReservation, reserve_external_call
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

CYCLE = date(2026, 10, 22)


def fresh_provider() -> str:
  return f"t_{uuid4().hex[:16]}"


async def reserve(
  session: AsyncSession,
  provider: str,
  purpose: str,
  purpose_cap: int | None,
  total_cap: int,
  subject: str | None = None,
  subject_cap: int | None = None,
) -> ExternalCallReservation:
  return await reserve_external_call(session, provider, CYCLE, purpose, purpose_cap, total_cap, subject, subject_cap)


async def calls(session: AsyncSession, provider: str, purpose: str) -> int:
  value = await session.scalar(
    text("SELECT calls FROM external_call_budget WHERE provider = :p AND cycle_start = :c AND purpose = :purpose"),
    {"p": provider, "c": CYCLE, "purpose": purpose},
  )
  return value or 0


async def subject_calls(session: AsyncSession, provider: str, purpose: str, subject: str) -> int:
  return await session.scalar(
    text("SELECT COALESCE(SUM(calls), 0)::int FROM external_call_subject_daily WHERE provider = :p AND purpose = :purpose AND subject = :s"),
    {"p": provider, "purpose": purpose, "s": subject},
  )


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "external_call_budget") as url:
    yield url


class TestReserveExternalCall:
  async def test_increments_the_total_and_the_purpose_on_an_allowed_call(self, session: AsyncSession) -> None:
    provider = fresh_provider()
    first = await reserve(session, provider, "composer", 10, 100)
    assert (first["ok"], first.get("total_calls")) == (True, 1)
    second = await reserve(session, provider, "refresh", 10, 100)
    assert (second["ok"], second.get("total_calls")) == (True, 2)
    assert await calls(session, provider, "_total") == 2
    assert await calls(session, provider, "composer") == 1
    assert await calls(session, provider, "refresh") == 1

  async def test_refuses_past_the_purpose_cap_and_leaves_every_counter_as_it_was(self, session: AsyncSession) -> None:
    provider = fresh_provider()
    assert (await reserve(session, provider, "composer", 2, 100))["ok"] is True
    assert (await reserve(session, provider, "composer", 2, 100))["ok"] is True
    assert await reserve(session, provider, "composer", 2, 100) == {"ok": False, "scope": "purpose"}
    assert await calls(session, provider, "composer") == 2
    assert await calls(session, provider, "_total") == 2
    # Another purpose still has room under the total.
    assert (await reserve(session, provider, "refresh", 2, 100))["ok"] is True

  async def test_refuses_past_the_total_cap_across_purposes(self, session: AsyncSession) -> None:
    provider = fresh_provider()
    assert (await reserve(session, provider, "composer", None, 2))["ok"] is True
    assert (await reserve(session, provider, "refresh", None, 2))["ok"] is True
    assert await reserve(session, provider, "mcp_lookup", None, 2) == {"ok": False, "scope": "total"}
    assert await calls(session, provider, "_total") == 2
    assert await calls(session, provider, "mcp_lookup") == 0
    # A priority caller passing a larger total (the reserve) still gets through.
    assert (await reserve(session, provider, "onboarding_lookup", None, 3))["ok"] is True

  async def test_caps_one_subject_per_day_without_touching_another_subject(self, session: AsyncSession) -> None:
    provider = fresh_provider()
    assert (await reserve(session, provider, "mcp_lookup", None, 100, "key-a", 2))["ok"] is True
    assert (await reserve(session, provider, "mcp_lookup", None, 100, "key-a", 2))["ok"] is True
    assert await reserve(session, provider, "mcp_lookup", None, 100, "key-a", 2) == {"ok": False, "scope": "subject"}
    assert await subject_calls(session, provider, "mcp_lookup", "key-a") == 2
    # The refused call was not charged to the purpose or the total either.
    assert await calls(session, provider, "mcp_lookup") == 2
    assert await calls(session, provider, "_total") == 2
    assert (await reserve(session, provider, "mcp_lookup", None, 100, "key-b", 2))["ok"] is True

  async def test_grants_exactly_the_cap_under_concurrency(self, scratch_url: str) -> None:
    provider = fresh_provider()
    cap = 5
    attempts = 20
    engine = create_async_engine(scratch_url, pool_size=attempts, max_overflow=0)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:

      async def attempt(i: int) -> ExternalCallReservation:
        async with sessions() as session, session.begin():
          return await reserve_external_call(session, provider, CYCLE, "composer" if i % 2 == 0 else "refresh", None, cap)

      results = await asyncio.gather(*(attempt(i) for i in range(attempts)))
      assert len([r for r in results if r["ok"]]) == cap
      assert all(r.get("scope") == "total" for r in results if not r["ok"])
      async with sessions() as session:
        assert await calls(session, provider, "_total") == cap
        assert await calls(session, provider, "composer") + await calls(session, provider, "refresh") == cap
    finally:
      await engine.dispose()

  async def test_refuses_total_as_a_purpose(self, session: AsyncSession) -> None:
    with pytest.raises(ExternalCallBudgetError) as raised:
      await reserve(session, fresh_provider(), "_total", None, 100)
    assert raised.value.code == "22023"

  async def test_runs_for_a_trusted_caller(self, session: AsyncSession) -> None:
    result = await reserve_external_call(session, fresh_provider(), CYCLE, "composer", None, 10)
    assert result["ok"] is True

  async def test_lets_the_server_use_the_response_cache_table(self, session: AsyncSession) -> None:
    key = uuid4().hex.ljust(64, "0")
    await session.execute(
      text("""
        INSERT INTO external_call_cache (provider, cache_key, response, expires_at)
        VALUES ('tic', :k, CAST(:response AS jsonb), now() + interval '1 day')
        ON CONFLICT (provider, cache_key) DO UPDATE SET response = excluded.response
      """),
      {"k": key, "response": json.dumps({"found": 1})},
    )
    response = await session.scalar(text("SELECT response FROM external_call_cache WHERE provider = 'tic' AND cache_key = :k"), {"k": key})
    assert response == {"found": 1}
