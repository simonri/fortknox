"""Port of tests/pg/bank-disconnect.pg.test.ts (13): the disconnect_bank_connection RPC, against the kept
configuration-writer and provider-session guards.

The RPC is mcp's (db_objects module mcp, python_service) and still a stub (api.mcp.service.disconnect_bank_connection,
stubs/banking.csv), so every case waits for mcp (needs_stub) with Accounted's expected values; wave 7 runs them.
Caller roles become session contexts (pg_world). Not here: the `anon` row of "denies %s" (no anonymous database caller,
PLAN 4.1 step 4; DECISIONS banking.tests.01). The three coordination cases run on a scratch database of this module's
own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.mcp import service as mcp_service
from api.tests.banking.pg_world import (
  as_service,
  as_user,
  backend_pid,
  bank_configuration_token,
  pending_refusal,
  refusal,
  rows,
  scalar,
  scratch_engine_for,
  statement_timeout,
  subset,
  wait_blocked,
)
from api.tests.fixtures.pg import Seeded, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.mcp.service.disconnect_bank_connection")]

STATE = """SELECT jsonb_build_object(
  'connection', (SELECT to_jsonb(b) FROM bank_connections b WHERE id = :id),
  'cash', (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM cash_accounts c WHERE company_id = :c),
  'transactions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM transactions t WHERE company_id = :c))"""


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: UUID
  session_id: str
  cash_ids: tuple[UUID, UUID]

  def on(self, session: AsyncSession) -> "World":
    return replace(self, session=session)

  async def token(self) -> str:
    return await bank_configuration_token(self.session, self.owner.company_id)

  async def disconnect(self, expected: str | None, actor: Any = "owner", id_: UUID | None = None) -> dict[str, Any]:
    user = str(self.owner.user_id) if actor == "owner" else (None if actor is None else str(actor))
    return await mcp_service.disconnect_bank_connection(
      self.session,
      str(self.owner.company_id),
      user,  # type: ignore[arg-type]
      str(id_ or self.connection_id),
      expected,  # type: ignore[arg-type]
    )

  async def state(self) -> dict[str, Any]:
    return await scalar(self.session, STATE, c=self.owner.company_id, id=self.connection_id)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  w = World(session, owner, uuid4(), str(uuid4()), (uuid4(), uuid4()))
  accounts = [{"uid": str(id_), "currency": "SEK", "ledger_account": f"193{i}", "enabled": True} for i, id_ in enumerate(w.cash_ids)]
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, bank_name, accounts_data, oauth_state, oauth_origin,
         authorization_id, last_synced_at)
       VALUES (:id, :c, :u, :s, 'active', 'Test bank', CAST(:a AS jsonb), :st, 'https://test.invalid', 'old-authorization', '2026-09-21T12:00:00Z')""",
    id=w.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    s=w.session_id,
    a=json.dumps(accounts),
    st=str(uuid4()),
  )
  for i, id_ in enumerate(w.cash_ids):
    await w.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, bank_connection_id, external_uid, is_primary, enabled, source, balance,
           iban)
         VALUES (:id, :c, :l, 'SEK', :b, :uid, :primary, true, 'enable_banking', 123.45, :iban)""",
      id=id_,
      c=owner.company_id,
      l=f"193{i}",
      b=w.connection_id,
      uid=str(id_),
      primary=i == 0,
      iban=f"SE000000000000000000000{i}",
    )
    await w.sql(
      """INSERT INTO transactions(company_id, user_id, currency, amount, date, description, cash_account_id, bank_connection_id, external_id, category)
         VALUES (:c, :u, 'SEK', -100, '2026-06-01', 'Disconnect fixture', :cash, :b, :ext, 'uncategorized')""",
      c=owner.company_id,
      u=owner.user_id,
      cash=id_,
      b=w.connection_id,
      ext=f"{id_}:transaction",
    )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


def without_updated_at(row: dict[str, Any]) -> dict[str, Any]:
  return {k: v for k, v in row.items() if k != "updated_at"}


class TestAtomicBankDisconnect:
  @pytest.mark.parametrize("role", ["authenticated", "service_role"])
  async def test_releases_both_claims_retaining_cash_identity_and_transactions(self, w: World, role: str) -> None:
    before = await w.state()
    expected = await w.token()
    if role == "service_role":
      await as_service(w.session)
    else:
      await as_user(w.session, w.owner.user_id, w.owner.company_id)
    assert await w.disconnect(expected) == {
      "connection_id": str(w.connection_id),
      "session_id": w.session_id,
      "bank_name": "Test bank",
      "released_cash_accounts": 2,
    }
    after = await w.state()
    connection = after["connection"]
    assert {k: connection[k] for k in ("status", "session_id", "oauth_state", "oauth_origin", "authorization_id")} == {
      "status": "revoked",
      "session_id": None,
      "oauth_state": None,
      "oauth_origin": None,
      "authorization_id": None,
    }
    assert connection["accounts_data"] == before["connection"]["accounts_data"]
    assert connection["last_synced_at"] == before["connection"]["last_synced_at"]
    assert after["transactions"] == before["transactions"]
    for i, cash in enumerate(after["cash"]):
      assert without_updated_at(cash) == {**without_updated_at(before["cash"][i]), "bank_connection_id": None, "external_uid": None}

  async def test_retains_a_posted_voucher_and_its_direct_bank_anchor_byte_for_byte(self, w: World) -> None:
    entry_id = uuid4()
    await w.sql(
      """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, voucher_number)
         VALUES (:id, :c, :u, :p, '2026-06-01', 'PG disconnect voucher', 'draft', 'manual', 0)""",
      id=entry_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      p=w.owner.fiscal_period_id,
    )
    await w.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1930', 0, 100), (:id, '2999', 100, 0)",
      id=entry_id,
    )
    await commit_journal_entry(w.session, w.owner.company_id, entry_id)
    await w.sql("UPDATE transactions SET journal_entry_id = :je WHERE cash_account_id = :cash", je=entry_id, cash=w.cash_ids[0])
    journal = """SELECT jsonb_build_object('entry', to_jsonb(j),
                   'lines', (SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM journal_entry_lines l WHERE journal_entry_id = j.id))
                 FROM journal_entries j WHERE id = :id"""
    before = await scalar(w.session, journal, id=entry_id)
    transactions = (await w.state())["transactions"]
    await w.disconnect(await w.token())
    assert await scalar(w.session, journal, id=entry_id) == before
    assert (await w.state())["transactions"] == transactions

  async def test_leaves_another_connection_and_its_cash_claim_unchanged(self, w: World) -> None:
    other_id = uuid4()
    await w.sql(
      "INSERT INTO bank_connections(id, company_id, user_id, status, session_id) VALUES (:id, :c, :u, 'active', :s)",
      id=other_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      s=str(uuid4()),
    )
    await w.sql(
      "INSERT INTO cash_accounts(company_id, ledger_account, currency, bank_connection_id, external_uid) VALUES (:c, '1939', 'SEK', :b, 'other-uid')",
      c=w.owner.company_id,
      b=other_id,
    )
    await w.disconnect(await w.token())
    held = await rows(
      w.session, "SELECT bank_connection_id, external_uid FROM cash_accounts WHERE company_id = :c AND ledger_account = '1939'", c=w.owner.company_id
    )
    assert held == [{"bank_connection_id": other_id, "external_uid": "other-uid"}]
    assert await scalar(w.session, "SELECT status FROM bank_connections WHERE id = :id", id=other_id) == "active"

  @pytest.mark.parametrize("change", ["session", "selection", "cash", "oauth-state"])
  async def test_refuses_stale_state_without_partial_effects(self, w: World, change: str) -> None:
    expected = await w.token()
    if change == "session":
      await w.sql("UPDATE bank_connections SET session_id = :s WHERE id = :id", s=str(uuid4()), id=w.connection_id)
    if change == "selection":
      await w.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,enabled}', 'false') WHERE id = :id", id=w.connection_id)
    if change == "cash":
      await w.sql("UPDATE cash_accounts SET name = 'Changed' WHERE id = :id", id=w.cash_ids[0])
    if change == "oauth-state":
      await w.sql("UPDATE bank_connections SET oauth_state = :s WHERE id = :id", s=str(uuid4()), id=w.connection_id)
    before = await w.state()
    refused = await refusal(w.session, w.disconnect(expected))
    assert (refused.code, refused.message) == ("PT409", "BANK_CONFIGURATION_CHANGED")
    assert await w.state() == before

  async def test_preserves_fresh_sync_observations_without_invalidating_the_configuration_token(self, w: World) -> None:
    expected = await w.token()
    await w.sql("UPDATE cash_accounts SET balance = 987.65 WHERE id = :id", id=w.cash_ids[0])
    await w.sql(
      """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,balance}', '987.65'), last_synced_at = '2026-09-21T13:00:00Z'
         WHERE id = :id""",
      id=w.connection_id,
    )
    await w.disconnect(expected)
    assert await scalar(w.session, "SELECT balance FROM cash_accounts WHERE id = :id", id=w.cash_ids[0]) == Decimal("987.65")

  async def test_permits_an_already_disconnected_row_and_returns_no_consent_on_the_second_call(self, w: World) -> None:
    await w.disconnect(await w.token())
    assert await w.disconnect(await w.token()) == {
      "connection_id": str(w.connection_id),
      "session_id": None,
      "bank_name": "Test bank",
      "released_cash_accounts": 0,
    }

  @pytest.mark.parametrize("kind", ["viewer", "foreign-user", "forged-actor", "null-actor"])
  async def test_denies(self, w: World, kind: str) -> None:
    expected = await w.token()
    if kind == "viewer":
      await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c", c=w.owner.company_id)
    await as_user(w.session, await insert_user(w.session) if kind == "foreign-user" else w.owner.user_id)
    actor: Any = uuid4() if kind == "forged-actor" else None if kind == "null-actor" else "owner"
    assert (await refusal(w.session, w.disconnect(expected, actor))).code == "42501"

  async def test_releases_a_deleted_companys_connection_as_service_role_the_owner_who_deleted_it_the_actor(self, w: World) -> None:
    # What company.deleted does after the archive (company-deleted-bank-feed-handler.ts): members stay on an archived company.
    await w.sql("UPDATE companies SET archived_at = now() WHERE id = :c", c=w.owner.company_id)
    expected = await w.token()
    await as_service(w.session)
    assert subset(await w.disconnect(expected), {"connection_id": str(w.connection_id), "session_id": w.session_id})
    assert subset((await w.state())["connection"], {"status": "revoked", "session_id": None})

  async def test_refuses_a_missing_connection(self, w: World) -> None:
    assert (await refusal(w.session, w.disconnect(await w.token(), "owner", uuid4()))).code == "P0002"

  async def test_refuses_a_null_token(self, w: World) -> None:
    assert (await refusal(w.session, w.disconnect(None))).code == "PT409"


# ── Coordination: two connections that really commit ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_disconnect") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_disconnect") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


class TestDisconnectCoordination:
  async def test_rolls_both_cash_releases_back_if_the_later_session_transition_is_busy(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      w = base.on(client)
      expected = await w.token()
      before = await w.state()
      await other.execute(text("SELECT lock_bank_provider_session('enablebanking', :s)"), {"s": base.session_id})
      refused = await refusal(client, w.disconnect(expected))
      assert (refused.code, refused.message) == ("PT409", "BANK_SESSION_BUSY")
      assert await w.state() == before
      await other.rollback()
      await client.rollback()

  async def test_takes_the_company_lock_before_any_cash_row_then_rejects_a_concurrently_renewed_session(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      expected = await base.on(client).token()
      await client.commit()
      await base.on(client).sql("UPDATE bank_connections SET session_id = :s WHERE id = :id", s=str(uuid4()), id=base.connection_id)
      await statement_timeout(other, "8s")
      pid = await backend_pid(other)
      pending = asyncio.create_task(base.on(other).disconnect(expected))
      await wait_blocked(scratch_engine, pid)
      await client.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c FOR UPDATE NOWAIT"), {"c": base.owner.company_id})
      await client.commit()
      assert (await pending_refusal(pending)).code == "PT409"
      await other.rollback()

  async def test_rejects_a_concurrent_configuration_writer_while_disconnect_owns_the_company(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await base.on(client).disconnect(await base.on(client).token())
      await statement_timeout(other, "3s")
      write = other.execute(text("INSERT INTO cash_accounts(company_id, ledger_account, currency) VALUES (:c, '1939', 'SEK')"), {"c": base.owner.company_id})
      assert (await pending_refusal(write)).code == "PT409"
      await other.rollback()
      await client.rollback()
