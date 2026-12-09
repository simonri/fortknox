"""Port of tests/pg/bank-session-revocation.pg.test.ts: the claim on a shared Enable Banking consent's revocation
(api.auth.bank_session_revocation, the port of claim_/finish_bank_session_revocation) and the kept SQL trigger
guard_bank_provider_session_claim that refuses an attachment once a claim exists.

Translated: the RPCs are Python services, so the service role the TS switched to before a claim is the API itself
(the role switch is gone, the claim it wrapped stays). 'allows authenticated normal attachment through the narrow
trigger' attaches as the signed-in user (as_user). Dropped under PLAN 4.1 step 4 (no anon/authenticated roles, no
grants): 'denies authenticated/anon access to claims and completion' (the claim is not reachable by a user at all)
and 'does not let an authenticated caller read the cross-company marker table'.

The two races need transactions that really commit on two connections, so they run on a scratch database of this
module's own (api.tests.fixtures.scratch).
"""

import re
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.bank_session_revocation import BankSessionRevocationError, claim_bank_session_revocation, finish_bank_session_revocation
from api.common.db.postgres import create_async_engine
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

PROVIDER = "enablebanking"

ATTACH = text("""
  INSERT INTO bank_connections (company_id, user_id, provider, session_id, status, aggregator, bic)
  VALUES (:c, :u, :bank, :s, :status, :agg, CASE WHEN :agg = 'open_payments' THEN 'SWEDSESS' END)
  RETURNING id
""")


async def connection(
  session: AsyncSession, owner: Seeded, session_id: str, status: str = "active", bank_provider: str = "seb-se", aggregator: str = "enable_banking"
) -> UUID:
  params = {"c": owner.company_id, "u": owner.user_id, "bank": bank_provider, "s": session_id, "status": status, "agg": aggregator}
  return (await session.execute(ATTACH, params)).scalar_one()


async def claim(session: AsyncSession, session_id: str) -> Any:
  return await claim_bank_session_revocation(session, PROVIDER, session_id)


async def finish(session: AsyncSession, session_id: str, token: str, succeeded: bool) -> bool:
  return await finish_bank_session_revocation(session, PROVIDER, session_id, token, succeeded)


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest.fixture
def session_id() -> str:
  return str(uuid4())


class TestProviderSessionRevocationClaims:
  @pytest.mark.parametrize("status", ["active", "pending_selection", "expired", "error"])
  async def test_retains_a_consent_with_a_holder(self, session: AsyncSession, owner: Seeded, session_id: str, status: str) -> None:
    await connection(session, owner, session_id, status)
    assert await claim(session, session_id) == {"claimed": False, "reason": "shared"}

  async def test_checks_a_holder_in_another_company_even_when_the_original_company_released_it(
    self, session: AsyncSession, owner: Seeded, session_id: str
  ) -> None:
    other_company = await seed_company(session)
    await connection(session, owner, session_id, "revoked")
    await connection(session, other_company, session_id, "active")
    assert await claim(session, session_id) == {"claimed": False, "reason": "shared"}

  async def test_counts_every_holder_even_when_stored_aspsp_names_differ_across_companies(self, session: AsyncSession, owner: Seeded, session_id: str) -> None:
    other_company = await seed_company(session)
    await connection(session, owner, session_id, "revoked", "nordea-se")
    await connection(session, other_company, session_id, "active", "nordea-corporate-se")
    assert await claim(session, session_id) == {"claimed": False, "reason": "shared"}

  async def test_does_not_let_a_changed_bank_label_bypass_an_existing_revocation_marker(self, session: AsyncSession, owner: Seeded, session_id: str) -> None:
    await claim(session, session_id)
    async with refused(session, "BANK_SESSION_REVOCATION_STARTED") as refusal:
      await connection(session, owner, session_id, "active", "lunar-se")
    assert refusal.sqlstate == "PT409"

  async def test_refuses_an_aspsp_label_passed_as_the_service_namespace(self, session: AsyncSession, session_id: str) -> None:
    with pytest.raises(BankSessionRevocationError, match="^BANK_SESSION_PROVIDER_INVALID$") as raised:
      await claim_bank_session_revocation(session, "seb-se", session_id)
    assert raised.value.sqlstate == "22023"

  async def test_claims_an_open_payments_session_in_its_own_namespace(self, session: AsyncSession, owner: Seeded, session_id: str) -> None:
    """20261012120000: one namespace per aggregator. An Enable Banking holder of the same id does not hold an Open
    Payments session, and the other way round."""
    await connection(session, owner, session_id, "active")
    claimed = await claim_bank_session_revocation(session, "openpayments", session_id)
    assert claimed["claimed"] is True
    assert await finish_bank_session_revocation(session, "openpayments", session_id, claimed["token"], True) is True
    assert await claim(session, session_id) == {"claimed": False, "reason": "shared"}

  async def test_retains_an_open_payments_session_with_an_open_payments_holder(self, session: AsyncSession, owner: Seeded, session_id: str) -> None:
    await connection(session, owner, session_id, "active", aggregator="open_payments")
    assert await claim_bank_session_revocation(session, "openpayments", session_id) == {"claimed": False, "reason": "shared"}

  async def test_lets_the_service_claim_an_unused_consent_finish_it_and_refuse_a_duplicate(self, session: AsyncSession, session_id: str) -> None:
    claimed = await claim(session, session_id)
    assert claimed["claimed"] is True and isinstance(claimed["token"], str)
    assert await claim(session, session_id) == {"claimed": False, "reason": "in-progress"}
    assert await finish(session, session_id, claimed["token"], True) is True
    assert await claim(session, session_id) == {"claimed": False, "reason": "already-revoked"}

  async def test_retains_the_marker_after_failure_and_gives_a_retry_a_new_completion_token(self, session: AsyncSession, session_id: str) -> None:
    first = await claim(session, session_id)
    assert await finish(session, session_id, first["token"], False) is True
    retry = await claim(session, session_id)
    assert retry["claimed"] is True
    assert retry["token"] != first["token"]
    assert await finish(session, session_id, first["token"], True) is False
    assert await finish(session, session_id, retry["token"], True) is True
    attempts = (
      await session.execute(text("SELECT attempts FROM bank_session_revocations WHERE provider = :p AND session_id = :s"), {"p": PROVIDER, "s": session_id})
    ).scalar_one()
    assert attempts == 2

  async def test_allows_a_retry_only_after_a_pending_lease_expires(self, session: AsyncSession, session_id: str) -> None:
    first = await claim(session, session_id)
    assert await claim(session, session_id) == {"claimed": False, "reason": "in-progress"}
    await session.execute(
      text("UPDATE bank_session_revocations SET lease_until = clock_timestamp() - interval '1 second' WHERE provider = :p AND session_id = :s"),
      {"p": PROVIDER, "s": session_id},
    )
    retry = await claim(session, session_id)
    assert retry["claimed"] is True
    assert retry["token"] != first["token"]

  @pytest.mark.parametrize("outcome", ["pending", "succeeded", "failed"])
  async def test_refuses_a_new_attachment_after_a_revocation_claim(self, session: AsyncSession, owner: Seeded, session_id: str, outcome: str) -> None:
    claimed = await claim(session, session_id)
    if outcome != "pending":
      await finish(session, session_id, claimed["token"], outcome == "succeeded")
    async with refused(session, "BANK_SESSION_REVOCATION_STARTED") as refusal:
      await connection(session, owner, session_id)
    assert refusal.sqlstate == "PT409"

  async def test_refuses_revival_of_a_revoked_row_after_the_consent_was_claimed(self, session: AsyncSession, owner: Seeded, session_id: str) -> None:
    connection_id = await connection(session, owner, session_id, "revoked")
    await claim(session, session_id)
    async with refused(session, "BANK_SESSION_REVOCATION_STARTED") as refusal:
      await session.execute(text("UPDATE bank_connections SET status = 'active' WHERE id = :id"), {"id": connection_id})
    assert refusal.sqlstate == "PT409"

  async def test_allows_authenticated_normal_attachment_through_the_narrow_trigger(self, session: AsyncSession, owner: Seeded, session_id: str) -> None:
    async with as_user(session, owner.user_id, owner.company_id):
      assert isinstance(await connection(session, owner, session_id), UUID)


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_session_revocation") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_bank_session_revocation", pool_size=3, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def _busy(statement: Any) -> None:
  with pytest.raises(DBAPIError) as raised:
    await statement
  cause = raised.value.orig.__cause__ if raised.value.orig is not None else None
  assert getattr(cause, "sqlstate", None) == "PT409"
  assert re.search("BANK_SESSION_BUSY", str(cause))


class TestCrossCompanyAttachmentAndRevocationRaces:
  @pytest.mark.parametrize("order", ["attach-first", "claim-first"])
  async def test_serializes_without_holding_a_transaction_across_http(self, scratch_engine: AsyncEngine, order: str) -> None:
    session_id = str(uuid4())
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      owner = await seed_company(seed)
      await seed.commit()

    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await other.execute(text("SET LOCAL statement_timeout = '3s'"))
      if order == "attach-first":
        await connection(client, owner, session_id)
        await _busy(claim(other, session_id))
        await other.rollback()
        await client.commit()
        assert await claim(other, session_id) == {"claimed": False, "reason": "shared"}
        await other.rollback()
      else:
        await claim(client, session_id)
        await _busy(connection(other, owner, session_id))
        await other.rollback()
        await client.commit()
        with pytest.raises(DBAPIError, match="BANK_SESSION_REVOCATION_STARTED"):
          await connection(other, owner, session_id)
        await other.rollback()
