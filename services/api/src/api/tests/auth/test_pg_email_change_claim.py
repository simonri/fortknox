"""Accounted's src/lib/auth/__tests__/email-change-claim.pg.test.ts: claim_email_change_request /
release_email_change_request (migration 20260903083000), the cross-instance gate in front of an email change.

Both RPCs are channels' python_service rows; until channels ports them they are PortStubs in api.mail.service, so
these cases are needs_stub. The claim's point is what a SECOND transaction sees, so like the TS (which committed
instead of rolling back) they run on a scratch database where every call commits. The TS's "authenticated user"
refusal is a call without a user id (Fortknox's caller is the trusted server path with the user passed in). Its last
case, that an end-user role can neither read nor write email_change_requests directly (RLS without policies), has no
counterpart: Fortknox has no end-user database role (PLAN 4.1 step 4).
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.mail import service as mail_service
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.mail.service.claim_email_change_request")]

WINDOW = 30 * 60


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "email_change_claim") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  yield eng
  await eng.dispose()


async def committed[T](engine: AsyncEngine, fn) -> T:
  async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
    return await fn(session)


async def new_user(engine: AsyncEngine) -> UUID:
  user_id = uuid4()

  async def insert(session: AsyncSession) -> None:
    await session.execute(
      text("INSERT INTO users (id, auth0_sub, email) VALUES (:id, :sub, :e)"), {"id": user_id, "sub": f"auth0|{user_id}", "e": f"{user_id}@test.invalid"}
    )

  await committed(engine, insert)
  return user_id


async def claim(engine: AsyncEngine, user_id: UUID | None, email: str, window: int = WINDOW) -> bool:
  return await committed(engine, lambda s: mail_service.claim_email_change_request(s, user_id, email, window))


async def release(engine: AsyncEngine, user_id: UUID | None) -> None:
  await committed(engine, lambda s: mail_service.release_email_change_request(s, user_id))


async def backdate_claim(engine: AsyncEngine, user_id: UUID, seconds: int) -> None:
  async def run(session: AsyncSession) -> None:
    await session.execute(
      text("UPDATE email_change_requests SET claimed_at = now() - make_interval(secs => :s) WHERE user_id = :u"), {"s": seconds, "u": user_id}
    )

  await committed(engine, run)


class TestClaimEmailChangeRequest:
  async def test_grants_the_first_claim_and_refuses_a_repeat_for_the_same_address_inside_the_window(self, engine: AsyncEngine) -> None:
    user_id = await new_user(engine)
    assert await claim(engine, user_id, "new@testbrand.example") is True
    assert await claim(engine, user_id, "new@testbrand.example") is False
    # Case and whitespace are not a different address.
    assert await claim(engine, user_id, "  New@Testbrand.example ") is False

  async def test_grants_a_claim_for_a_different_address_while_one_is_held(self, engine: AsyncEngine) -> None:
    user_id = await new_user(engine)
    assert await claim(engine, user_id, "first@testbrand.example") is True
    assert await claim(engine, user_id, "second@testbrand.example") is True
    assert await claim(engine, user_id, "first@testbrand.example") is True

  async def test_grants_a_repeat_once_the_held_claim_is_older_than_the_window(self, engine: AsyncEngine) -> None:
    user_id = await new_user(engine)
    assert await claim(engine, user_id, "new@testbrand.example") is True
    await backdate_claim(engine, user_id, WINDOW + 5)
    assert await claim(engine, user_id, "new@testbrand.example") is True
    assert await claim(engine, user_id, "new@testbrand.example") is False

  async def test_lets_exactly_one_of_three_concurrent_claimers_through(self, engine: AsyncEngine) -> None:
    user_id = await new_user(engine)
    results = await asyncio.gather(*(claim(engine, user_id, "new@testbrand.example") for _ in range(3)))
    assert sum(1 for r in results if r) == 1

  async def test_keeps_claims_per_user(self, engine: AsyncEngine) -> None:
    a, b = await new_user(engine), await new_user(engine)
    assert await claim(engine, a, "shared@testbrand.example") is True
    assert await claim(engine, b, "shared@testbrand.example") is True

  async def test_release_drops_the_claim_so_the_same_address_can_be_requested_again(self, engine: AsyncEngine) -> None:
    user_id = await new_user(engine)
    assert await claim(engine, user_id, "new@testbrand.example") is True
    await release(engine, user_id)
    assert await claim(engine, user_id, "new@testbrand.example") is True

  async def test_release_only_touches_the_caller(self, engine: AsyncEngine) -> None:
    a, b = await new_user(engine), await new_user(engine)
    assert await claim(engine, a, "a@testbrand.example") is True
    assert await claim(engine, b, "b@testbrand.example") is True
    await release(engine, a)
    assert await claim(engine, b, "b@testbrand.example") is False

  async def test_rejects_an_empty_address_and_a_non_positive_window(self, engine: AsyncEngine) -> None:
    user_id = await new_user(engine)
    with pytest.raises(mail_service.EmailChangeClaimError, match="requires an address"):
      await claim(engine, user_id, "   ")
    with pytest.raises(mail_service.EmailChangeClaimError, match="positive window"):
      await claim(engine, user_id, "new@testbrand.example", 0)

  async def test_refuses_unauthenticated_callers(self, engine: AsyncEngine) -> None:
    with pytest.raises(mail_service.EmailChangeClaimError, match="authenticated user"):
      await claim(engine, None, "x@testbrand.example", 60)
    with pytest.raises(mail_service.EmailChangeClaimError, match="authenticated user"):
      await release(engine, None)
