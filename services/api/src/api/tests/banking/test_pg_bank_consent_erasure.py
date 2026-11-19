"""Port of tests/pg/bank-consent-erasure.pg.test.ts (6): the erasure branch of the kept guard_bank_configuration_writer
trigger (a revoke-shaped bank_connections update by a caller holding EXECUTE on erase_user_personal_data).

The erasure capability was a database grant. Fortknox connects as the schema owner and has no database roles (PLAN 4.1
step 4; DECISIONS 2026-11-15 keeps `has_function_privilege` checks literal), so the guard's privilege test is always
true for the application:
- "keeps the private erasure capability unavailable to %s" (three grant probes on roles that no longer exist) and
  "does not grant a former member direct access to the privileged revoke path" (an RLS-filtered update) are not here
  (DECISIONS banking.tests.01).
- "rejects the revoke path without erasure privilege even when the role bypasses RLS" is a strict xfail with
  Accounted's expected 42501 (the platform.tests.02 precedent for guards that branch on the database role): every
  revoke-shaped write by the application takes the erasure branch (FOLLOWUPS).
The two coordination cases run on a scratch database of this module's own.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.banking.pg_world import as_user, backend_pid, pending_refusal, refusal, scalar, scratch_engine_for, wait_blocked
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

REVOKE = """UPDATE bank_connections SET status = 'revoked', session_id = NULL, authorization_id = NULL, oauth_state = NULL, accounts_data = NULL
  WHERE id = :id"""


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return replace(self, session=session)

  async def after_membership_removal(self) -> None:
    await self.session.execute(
      text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": self.owner.company_id, "u": self.owner.user_id}
    )
    await as_user(self.session, self.owner.user_id)

  async def revoke(self, extra: str = "") -> Any:
    return await self.session.execute(text(REVOKE.replace("accounts_data = NULL", f"accounts_data = NULL{extra}")), {"id": self.connection_id})

  async def state(self) -> dict[str, Any]:
    row = (
      await self.session.execute(
        text("SELECT status, session_id, authorization_id, oauth_state, accounts_data, bank_name FROM bank_connections WHERE id = :id"),
        {"id": self.connection_id},
      )
    ).mappings()
    return dict(row.one())


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  w = World(session, owner, uuid4())
  await session.execute(
    text("""INSERT INTO bank_connections(id, company_id, user_id, provider, status, session_id, authorization_id, oauth_state, accounts_data)
            VALUES (:id, :c, :u, 'seb-se', 'active', :s, 'synthetic-authorization', 'synthetic-state', '[]')"""),
    {"id": w.connection_id, "c": owner.company_id, "u": owner.user_id, "s": str(uuid4())},
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestBankConsentErasureConfigurationBoundary:
  async def test_allows_the_privileged_erasure_context_to_revoke_after_removing_memberships(self, w: World) -> None:
    await w.after_membership_removal()
    await w.revoke()
    state = await w.state()
    assert {k: state[k] for k in ("status", "session_id", "authorization_id", "oauth_state", "accounts_data")} == {
      "status": "revoked",
      "session_id": None,
      "authorization_id": None,
      "oauth_state": None,
      "accounts_data": None,
    }

  @pytest.mark.xfail(
    strict=True,
    reason="Fortknox connects as the owner of erase_user_personal_data, so the guard's erasure branch always applies (PLAN 4.1 step 4)",
  )
  async def test_rejects_the_revoke_path_without_erasure_privilege(self, w: World) -> None:
    await w.after_membership_removal()
    before = await w.state()
    assert (await refusal(w.session, w.revoke())).code == "42501"
    assert await w.state() == before

  @pytest.mark.parametrize("extra", ["bank_name='changed'", "last_synced_at=now()", "provider='changed'"])
  async def test_does_not_permit_unrelated_changes_during_erasure(self, w: World, extra: str) -> None:
    await w.after_membership_removal()
    assert (await refusal(w.session, w.revoke(f", {extra}"))).code == "42501"


# ── Coordination: two connections that really commit ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_consent_erasure") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_consent_erasure") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


class TestErasureCoordination:
  async def test_refuses_a_repair_first_conflict_and_rolls_back_membership_removal(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await client.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": base.owner.company_id})
      await base.on(other).after_membership_removal()
      assert (await pending_refusal(base.on(other).revoke())).code == "PT409"
      await other.rollback()
      assert (await base.on(client).state())["status"] == "active"
      members = "SELECT count(*) FROM company_members WHERE company_id = :c AND user_id = :u"
      assert await scalar(client, members, c=base.owner.company_id, u=base.owner.user_id) == 1
      await client.rollback()

  async def test_holds_the_company_boundary_until_an_erasure_first_revoke_commits(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await base.on(client).after_membership_removal()
      await base.on(client).revoke()
      pid = await backend_pid(other)
      pending = asyncio.create_task(other.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": base.owner.company_id}))
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      await pending
      assert (await base.on(other).state())["status"] == "revoked"
      await other.rollback()
