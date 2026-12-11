"""Port of tests/pg/idempotency-claims.pg.test.ts: claim_idempotency_key (migration 20261016004000) and the
idempotency_keys claim shape.

The RPC is python_service: api.idempotency.service._claim_in_database is its port and answers the function's jsonb
outcome as a dict, so the cases call it and compare those dicts verbatim. complete() and abandon() are the TS's raw
statements. The concurrent cases need transactions that really commit and a lock that really blocks, so they run on a
scratch database of this module's own (api.tests.fixtures.scratch), one session per connection.

- 'is refused to anon and authenticated, and runs for the service role' keeps its service half (a trusted call); the
  permission-denied half is EXECUTE grants, dropped under PLAN 4.1 step 4 (no roles in Fortknox).
- 'refuses ... a TTL out of range' runs its company and key halves; the port takes no TTL argument (the claim TTL is
  the constant IDEMPOTENCY_CLAIM_TTL_SECONDS, every caller passed it), so the p_claim_ttl_seconds refusal has no
  counterpart.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.idempotency import service as idempotency
from api.idempotency.service import IdempotencyClaimTarget, IdempotencyScope
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, seed_company, step
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio


async def claim(
  session: AsyncSession, user_id: UUID, company_id: UUID | None, key: str, request_hash: str, scope: IdempotencyScope | None = None
) -> dict[str, Any]:
  target = IdempotencyClaimTarget(
    user_id=user_id,
    company_id=company_id,
    scope=scope or ("company_create" if company_id is None else "api_route"),
    key=key,
    request_hash=request_hash,
  )
  answer = await idempotency._claim_in_database(session, target)
  assert answer is not None
  return answer


async def complete(session: AsyncSession, claim_id: str, body: dict[str, Any], company_id: UUID | None = None) -> int:
  """What the app's claim.complete() writes (src/lib/api/idempotency.ts)."""
  async with session.begin_nested():
    result = await session.execute(
      text("""
        UPDATE idempotency_keys
           SET state = 'completed', response_status = 'success', response_body = CAST(:body AS jsonb),
               expires_at = now() + interval '24 hours', company_id = coalesce(CAST(:c AS uuid), company_id)
         WHERE id = :id AND state = 'in_progress'
      """),
      {"id": claim_id, "body": json.dumps(body), "c": company_id},
    )
  return result.rowcount


async def abandon(session: AsyncSession, claim_id: str) -> None:
  """Simulate a claim whose request was killed: age it past its TTL."""
  await step(session, text("UPDATE idempotency_keys SET expires_at = now() - interval '1 second' WHERE id = :id"), {"id": claim_id})


async def rows_for(session: AsyncSession, user_id: UUID, key: str) -> list[dict[str, Any]]:
  result = await session.execute(
    text("SELECT id, company_id, state, request_hash FROM idempotency_keys WHERE user_id = :u AND key = :k"), {"u": user_id, "k": key}
  )
  return [dict(row._mapping) for row in result]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "idempotency_claims") as url:
    yield url


@pytest_asyncio.fixture
async def sessions(scratch_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
  engine = create_async_engine(scratch_url, pool_size=10, max_overflow=0)
  try:
    yield async_sessionmaker(engine, expire_on_commit=False)
  finally:
    await engine.dispose()


async def committed_burst(sessions: async_sessionmaker[AsyncSession], user_id: UUID, company_id: UUID | None, key: str) -> list[dict[str, Any]]:
  async def attempt() -> dict[str, Any]:
    async with sessions() as session, session.begin():
      return await claim(session, user_id, company_id, key, "h")

  return list(await asyncio.gather(*(attempt() for _ in range(8))))


class TestConcurrentClaims:
  async def test_lets_exactly_one_of_two_concurrent_claims_win_the_second_waits_on_the_lock_then_sees_the_claim(
    self, sessions: async_sessionmaker[AsyncSession]
  ) -> None:
    async with sessions() as setup, setup.begin():
      seeded = await seed_company(setup)
    key = str(uuid4())
    async with sessions() as first, sessions() as second:
      await first.begin()
      won = await claim(first, seeded.user_id, seeded.company_id, key, "h")
      assert won["outcome"] == "claimed"

      async def second_claim() -> dict[str, Any]:
        async with second.begin():
          return await claim(second, seeded.user_id, seeded.company_id, key, "h")

      # The first transaction still holds the key's lock: the second claim blocks instead of deciding on a snapshot
      # that cannot see the claim.
      waiting = asyncio.ensure_future(second_claim())
      done, _ = await asyncio.wait({waiting}, timeout=0.3)
      assert not done, "the second claim should still wait on the lock"

      await first.commit()
      assert (await waiting)["outcome"] == "in_progress"
    async with sessions() as check:
      assert len(await rows_for(check, seeded.user_id, key)) == 1

  async def test_admits_one_claim_out_of_a_burst_of_eight_on_separate_connections(self, sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as setup, setup.begin():
      seeded = await seed_company(setup)
    key = str(uuid4())
    outcomes = await committed_burst(sessions, seeded.user_id, seeded.company_id, key)
    assert len([o for o in outcomes if o["outcome"] == "claimed"]) == 1
    assert len([o for o in outcomes if o["outcome"] == "in_progress"]) == 7
    async with sessions() as check:
      assert len(await rows_for(check, seeded.user_id, key)) == 1

  async def test_admits_one_company_create_claim_out_of_a_burst_the_claim_before_any_company_exists(self, sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as setup, setup.begin():
      user_id = await insert_user(setup)
    key = str(uuid4())
    outcomes = await committed_burst(sessions, user_id, None, key)
    assert len([o for o in outcomes if o["outcome"] == "claimed"]) == 1
    assert len([o for o in outcomes if o["outcome"] == "in_progress"]) == 7
    async with sessions() as check:
      rows = await rows_for(check, user_id, key)
    assert len(rows) == 1
    assert rows[0]["company_id"] is None
    assert rows[0]["state"] == "in_progress"


class TestAbandonedClaims:
  async def test_takes_over_a_claim_past_its_ttl_in_the_same_call_and_leaves_one_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    key = str(uuid4())
    abandoned = await claim(session, s.user_id, s.company_id, key, "h")
    await abandon(session, abandoned["claim_id"])

    taken = await claim(session, s.user_id, s.company_id, key, "h")
    assert taken["outcome"] == "claimed"
    assert taken["claim_id"] != abandoned["claim_id"]
    rows = await rows_for(session, s.user_id, key)
    assert len(rows) == 1
    assert str(rows[0]["id"]) == taken["claim_id"]

    # The overtaken request finishing late stores nothing over the new claim.
    assert await complete(session, abandoned["claim_id"], {"late": True}) == 0

  async def test_takes_over_an_abandoned_claim_whatever_body_it_carried(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    key = str(uuid4())
    abandoned = await claim(session, s.user_id, s.company_id, key, "first body")
    await abandon(session, abandoned["claim_id"])
    assert (await claim(session, s.user_id, s.company_id, key, "second body"))["outcome"] == "claimed"

  async def test_does_not_take_over_a_claim_younger_than_its_ttl(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    key = str(uuid4())
    await claim(session, s.user_id, s.company_id, key, "h")
    assert (await claim(session, s.user_id, s.company_id, key, "h"))["outcome"] == "in_progress"

  async def test_takes_over_an_abandoned_company_create_claim(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    key = str(uuid4())
    abandoned = await claim(session, user_id, None, key, "h")
    await abandon(session, abandoned["claim_id"])
    taken = await claim(session, user_id, None, key, "h")
    assert taken["outcome"] == "claimed"
    assert len(await rows_for(session, user_id, key)) == 1

  async def test_lets_a_response_past_its_24_h_give_way_to_a_new_claim(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    key = str(uuid4())
    first = await claim(session, s.user_id, s.company_id, key, "h")
    await complete(session, first["claim_id"], {"data": {"id": "inv-1"}})
    await abandon(session, first["claim_id"])
    assert (await claim(session, s.user_id, s.company_id, key, "other"))["outcome"] == "claimed"


class TestReplayAndKeyReuse:
  async def test_replays_a_completed_key(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    key = str(uuid4())
    first = await claim(session, s.user_id, s.company_id, key, "h")
    assert await complete(session, first["claim_id"], {"data": {"id": "inv-1"}}) == 1

    assert await claim(session, s.user_id, s.company_id, key, "h") == {
      "outcome": "replay",
      "response_status": "success",
      "response_body": {"data": {"id": "inv-1"}},
    }

  async def test_answers_reuse_for_the_same_key_with_another_body_completed_or_still_in_progress(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    in_flight = str(uuid4())
    await claim(session, s.user_id, s.company_id, in_flight, "body-a")
    assert (await claim(session, s.user_id, s.company_id, in_flight, "body-b"))["outcome"] == "reuse"

    done = str(uuid4())
    first = await claim(session, s.user_id, s.company_id, done, "body-a")
    await complete(session, first["claim_id"], {})
    assert (await claim(session, s.user_id, s.company_id, done, "body-b"))["outcome"] == "reuse"

  async def test_keeps_keys_per_company_the_same_key_in_another_company_is_another_write(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    await insert_company_member(session, other.company_id, s.user_id, "owner")
    key = str(uuid4())
    assert (await claim(session, s.user_id, s.company_id, key, "h"))["outcome"] == "claimed"
    assert (await claim(session, s.user_id, other.company_id, key, "h"))["outcome"] == "claimed"

  async def test_replays_a_company_create_under_the_company_it_created_and_never_matches_a_company_scoped_key_or_another_user(
    self, session: AsyncSession
  ) -> None:
    s = await seed_company(session)
    key = str(uuid4())

    # A key spent on a company-scoped write never answers a company create.
    scoped = await claim(session, s.user_id, s.company_id, key, "h")
    await complete(session, scoped["claim_id"], {})
    create = await claim(session, s.user_id, None, key, "h")
    assert create["outcome"] == "claimed"

    # Completing names the created company; the replay is per (user, scope, key).
    created = await seed_company(session)
    assert await complete(session, create["claim_id"], {"data": {"id": str(created.company_id)}}, created.company_id) == 1
    replay = await claim(session, s.user_id, None, key, "h")
    assert replay["outcome"] == "replay"
    assert replay["response_body"] == {"data": {"id": str(created.company_id)}}
    assert (await claim(session, s.user_id, None, key, "other"))["outcome"] == "reuse"

    other_user = await insert_user(session)
    assert (await claim(session, other_user, None, key, "h"))["outcome"] == "claimed"


class TestAccessAndArguments:
  async def test_runs_for_the_service_role(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert (await claim(session, s.user_id, s.company_id, str(uuid4()), "h"))["outcome"] == "claimed"

  async def test_refuses_a_claim_without_a_company_outside_company_create_and_a_blank_key(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    with pytest.raises(ValueError, match="needs a company"):
      await claim(session, s.user_id, None, str(uuid4()), "h", "api_route")
    with pytest.raises(ValueError, match="required"):
      await claim(session, s.user_id, s.company_id, "  ", "h")


class TestClaimShape:
  async def test_keeps_a_completed_row_complete_a_response_status_and_a_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "idempotency_keys_response_matches_state"):
      await session.execute(
        text("INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, state) VALUES (:u, :c, :k, 'h', 'completed')"),
        {"u": s.user_id, "c": s.company_id, "k": str(uuid4())},
      )
    async with refused(session, "idempotency_keys_company_id_not_null"):
      await session.execute(
        text("INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, response_status) VALUES (:u, NULL, :k, 'h', 'success')"),
        {"u": s.user_id, "k": str(uuid4())},
      )

  async def test_allows_a_claim_without_a_company_only_for_company_create_one_in_flight_per_user_and_key(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with refused(session, "idempotency_keys_company_id_not_null"):
      await session.execute(
        text("""
          INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, scope, state, response_status)
          VALUES (:u, NULL, :k, 'h', 'mcp_tool', 'in_progress', NULL)
        """),
        {"u": user_id, "k": str(uuid4())},
      )

    key = str(uuid4())
    insert_claim = text("""
      INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, scope, state, response_status)
      VALUES (:u, NULL, :k, 'h', 'company_create', 'in_progress', NULL)
    """)
    await step(session, insert_claim, {"u": user_id, "k": key})
    async with refused(session, "idx_idempotency_keys_company_create_claim"):
      await session.execute(insert_claim, {"u": user_id, "k": key})
