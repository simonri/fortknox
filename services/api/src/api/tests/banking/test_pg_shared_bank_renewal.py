"""Port of tests/pg/shared-bank-renewal.pg.test.ts (12): renew_shared_bank_connection
(api.open_banking.session_sharing, the python_service port), which moves one sibling bank_connections row from the
old consent to a renewed one and re-points its cash_accounts mirrors, atomically.

The TS called the SQL RPC as the service role; the port is called on the trusted server path (no user in the session
context). "denies direct %s calls to this system operation" pinned that only the service role could EXECUTE it:
Fortknox has no database roles or grants (PLAN 4.1 step 4), so the authenticated row asserts that no SQL function of
that name is left for a database caller (the supersede precedent, DECISIONS banking.tests.01), and the anon row is
not ported. The race runs on a scratch database of this module's own; the seeds are committed first, as the TS
committed its beforeEach.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.open_banking.session_sharing import renew_shared_bank_connection
from api.tests.banking.pg_world import (
  as_service,
  backend_pid,
  refusal,
  scalar,
  scratch_engine_for,
  statement_timeout,
  subset,
  wait_blocked,
)
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = [
  {"uid": "renewal-old-a", "iban": "SE0000000000000000000071", "currency": "SEK", "enabled": True, "ledger_account": "1930", "dedup_scope": "stable-a"},
  {"uid": "renewal-old-b", "iban": "SE0000000000000000000072", "currency": "EUR", "enabled": False, "ledger_account": "1932", "dedup_scope": "stable-b"},
]
RENEWED = [{"uid": f"renewal-new-{i}", "iban": a["iban"], "currency": a["currency"]} for i, a in enumerate(ACCOUNTS)]


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  source: Seeded
  connection_id: str
  source_id: str
  cash_ids: list[str]

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.source, self.connection_id, self.source_id, self.cash_ids)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def renew(self, provider: Any = None) -> dict[str, Any]:
    # The TS sent JSON.stringify(provider) as the jsonb argument.
    accounts = json.loads(json.dumps(RENEWED if provider is None else provider))
    return await renew_shared_bank_connection(
      self.session, self.owner.company_id, self.connection_id, self.source_id, "renewal-old-session", "renewal-new-session", "2026-12-20T00:00:00Z", accounts
    )

  async def state(self) -> dict[str, Any]:
    return await scalar(
      self.session,
      """SELECT jsonb_build_object('connection', (SELECT to_jsonb(b) FROM bank_connections b WHERE id = :id),
           'cash', (SELECT jsonb_agg(to_jsonb(c) ORDER BY ledger_account) FROM cash_accounts c WHERE company_id = :c),
           'transactions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM transactions t WHERE company_id = :c))""",
      id=self.connection_id,
      c=self.owner.company_id,
    )


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  source = await seed_company(session)
  w = World(session, owner, source, str(uuid4()), str(uuid4()), [str(uuid4()), str(uuid4())])
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
       VALUES (:id, :c, :u, 'renewal-old-session', 'expired', CAST(:a AS jsonb)),
              (:sid, :sc, :su, 'renewal-new-session', 'pending_selection', CAST(:r AS jsonb))""",
    id=w.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    a=json.dumps(ACCOUNTS),
    sid=w.source_id,
    sc=source.company_id,
    su=source.user_id,
    r=json.dumps(RENEWED),
  )
  for i, account in enumerate(ACCOUNTS):
    await w.sql(
      """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source, bank_connection_id, external_uid, enabled, is_primary, name)
         VALUES (:id, :c, :l, :cur, :iban, 'enable_banking', :b, :uid, :e, :p, 'Existing name')""",
      id=w.cash_ids[i],
      c=owner.company_id,
      l=account["ledger_account"],
      cur=account["currency"],
      iban=account["iban"],
      b=w.connection_id,
      uid=account["uid"],
      e=account["enabled"],
      p=i == 0,
    )
  await w.sql(
    """INSERT INTO transactions(company_id, user_id, date, amount, currency, description, cash_account_id)
       VALUES (:c, :u, '2026-06-01', 25, 'SEK', 'PG shared renewal', :ca)""",
    c=owner.company_id,
    u=owner.user_id,
    ca=w.cash_ids[0],
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestSharedBankRenewal:
  @pytest.mark.parametrize("status", ["expired", "error", "pending_selection", "active"])
  async def test_atomically_renews_a_sibling_and_its_existing_mirrors(self, w: World, status: str) -> None:
    await w.sql("UPDATE bank_connections SET status = :s WHERE id = :id", id=w.connection_id, s=status)
    await as_service(w.session)
    assert await w.renew() == {"applied": True, "remapped": 2, "unmatched": 0}
    after = await w.state()
    assert subset(
      after["connection"],
      {
        "session_id": "renewal-new-session",
        "status": status if status == "pending_selection" else "active",
        "accounts_data": [{**a, "uid": RENEWED[i]["uid"]} for i, a in enumerate(ACCOUNTS)],
      },
    )
    assert subset(
      after["cash"],
      [
        {
          "id": w.cash_ids[i],
          "external_uid": RENEWED[i]["uid"],
          "ledger_account": a["ledger_account"],
          "enabled": a["enabled"],
          "is_primary": i == 0,
          "name": "Existing name",
        }
        for i, a in enumerate(ACCOUNTS)
      ],
    )
    assert after["transactions"][0]["cash_account_id"] == w.cash_ids[0]

  async def test_preserves_a_selection_and_observations_changed_before_the_renewal_acquired_its_locks(self, w: World) -> None:
    await w.sql(
      """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0}', accounts_data->0 || CAST(:patch AS jsonb)),
           last_synced_at = '2026-09-21T12:00:00Z' WHERE id = :id""",
      id=w.connection_id,
      patch='{"enabled":false,"balance":456.78,"balance_updated_at":"2026-09-21T12:00:00Z","accepted_history_days":30}',
    )
    await w.renew()
    after = await w.state()
    assert subset(after["connection"]["accounts_data"][0], {"enabled": False, "balance": 456.78, "accepted_history_days": 30, "dedup_scope": "stable-a"})
    assert subset(after["cash"][0], {"enabled": False, "balance": 456.78})

  async def test_rolls_back_session_routing_and_both_cash_uids_when_the_last_mirror_fails(self, w: World) -> None:
    await w.sql(
      """UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{1}', accounts_data->1 || CAST(:patch AS jsonb)) WHERE id = :id""",
      id=w.connection_id,
      patch='{"balance":"invalid-number","balance_updated_at":"2026-09-21T12:00:00Z"}',
    )
    before = await w.state()
    assert (await refusal(w.session, w.renew())).code == "22P02"
    assert await w.state() == before

  @pytest.mark.parametrize("changed", ["revoked", "changed-session"])
  async def test_skips_a_sibling_read_by_an_earlier_fan_out_scan(self, w: World, changed: str) -> None:
    if changed == "revoked":
      await w.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=w.connection_id)
    else:
      await w.sql("UPDATE bank_connections SET session_id = 'another-session' WHERE id = :id", id=w.connection_id)
    before = await w.state()
    assert await w.renew() == {"applied": False, "reason": "connection-changed"}
    assert await w.state() == before

  async def test_refuses_an_obsolete_source_connection(self, w: World) -> None:
    await w.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=w.source_id)
    refused = await refusal(w.session, w.renew())
    assert (refused.code, refused.message) == ("PT409", "BANK_RENEWAL_SOURCE_CHANGED")

  async def test_retains_and_reports_accounts_the_new_consent_does_not_cover(self, w: World) -> None:
    assert await w.renew([RENEWED[0]]) == {"applied": True, "remapped": 1, "unmatched": 1}
    after = await w.state()
    assert after["connection"]["accounts_data"][1] == ACCOUNTS[1]
    assert after["cash"][1]["external_uid"] == ACCOUNTS[1]["uid"]

  async def test_matches_both_iban_and_currency(self, w: World) -> None:
    assert await w.renew([{**RENEWED[0], "currency": "USD"}, RENEWED[1]]) == {"applied": True, "remapped": 1, "unmatched": 1}
    assert (await w.state())["cash"][0]["external_uid"] == ACCOUNTS[0]["uid"]

  async def test_refuses_ambiguous_provider_identities_without_changing_the_session(self, w: World) -> None:
    refused = await refusal(w.session, w.renew([*RENEWED, {**RENEWED[0], "uid": "second-resource"}]))
    assert (refused.code, refused.message) == ("PT409", "BANK_RENEWAL_IDENTITY_AMBIGUOUS")

  async def test_refuses_a_retained_uid_that_now_identifies_another_physical_account(self, w: World) -> None:
    refused = await refusal(w.session, w.renew([{"uid": ACCOUNTS[0]["uid"], "iban": "SE9999999999999999999999", "currency": "SEK"}, RENEWED[1]]))
    assert (refused.code, refused.message) == ("PT409", "BANK_RENEWAL_IDENTITY_CHANGED")

  async def test_permutes_provider_uids_without_changing_cash_identities(self, w: World) -> None:
    provider = [{**RENEWED[0], "uid": ACCOUNTS[1]["uid"]}, {**RENEWED[1], "uid": ACCOUNTS[0]["uid"]}]
    await w.renew(provider)
    assert subset((await w.state())["cash"], [{"id": cash_id, "external_uid": provider[i]["uid"]} for i, cash_id in enumerate(w.cash_ids)])

  async def test_denies_direct_authenticated_calls_to_this_system_operation(self, session: AsyncSession) -> None:
    # Only the service role could EXECUTE the SQL function. Its Python port is reached by the server alone, and no SQL
    # function of that name is left for a database caller to reach.
    assert await scalar(session, "SELECT count(*)::int FROM pg_proc WHERE proname = 'renew_shared_bank_connection'") == 0


# ── Race: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "shared_bank_renewal") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_shared_bank_renewal") as engine:
    yield engine


class TestSharedBankRenewalRace:
  async def test_waits_for_company_first_configuration_and_rechecks_a_disconnect_before_writing(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      base = await set_up(seed)
      await seed.commit()
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await statement_timeout(other, "8s")
      await client.execute(text("UPDATE bank_connections SET status = 'revoked' WHERE id = :id"), {"id": base.connection_id})
      pid = await backend_pid(other)
      pending = asyncio.create_task(base.on(other).renew())
      try:
        await wait_blocked(scratch_engine, pid)
        # The waiter must not own rows ahead of the company lock.
        await client.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c FOR UPDATE NOWAIT"), {"c": base.owner.company_id})
        await client.commit()
        assert await pending == {"applied": False, "reason": "connection-changed"}
      finally:
        if not pending.done():
          pending.cancel()
        await other.rollback()

