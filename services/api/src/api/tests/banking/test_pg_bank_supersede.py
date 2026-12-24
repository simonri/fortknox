"""Port of tests/pg/bank-supersede.pg.test.ts (21): the supersede_bank_connections RPC (api.open_banking.supersede),
against the kept configuration-writer and provider-session guards.

Caller roles become session contexts (pg_world). "denies the %s role" was the RPC's EXECUTE grant (service role only):
Fortknox has no database roles (PLAN 4.1 step 4), so the case asserts what replaced the grant, that no SQL function of
that name is left for a database caller (DECISIONS banking.tests.01, the bookkeeping.tests.02 precedent); the actor
and membership checks it also exercised are "denies a viewer" and "denies an unknown service actor". The two races
run on a scratch database of this module's own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.open_banking.supersede import supersede_bank_connections
from api.tests.banking.pg_world import (
  as_service,
  backend_pid,
  bank_configuration_token,
  pending_refusal,
  refusal,
  scalar,
  scratch_engine_for,
  statement_timeout,
  wait_blocked,
)
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000061"
NEW_ACCOUNT: dict[str, Any] = {"uid": "new-uid", "iban": IBAN, "currency": "SEK", "enabled": True, "dedup_scope": IBAN}
OLD_ACCOUNT: dict[str, Any] = {"uid": "old-uid", "iban": IBAN, "currency": "SEK", "enabled": True, "ledger_account": "1930", "dedup_scope": "legacy-scope"}

STATE = """SELECT jsonb_build_object(
  'connections', (SELECT jsonb_agg(to_jsonb(b) ORDER BY id) FROM bank_connections b WHERE company_id = :c),
  'cash', (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM cash_accounts c WHERE company_id = :c),
  'transactions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM transactions t WHERE company_id = :c))"""


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  survivor_id: UUID
  old_id: UUID
  old_session: str
  new_session: str
  cash_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.survivor_id, self.old_id, self.old_session, self.new_session, self.cash_id)

  async def token(self) -> str:
    return await bank_configuration_token(self.session, self.owner.company_id)

  async def supersede(self, expected: str, preserve: list[str] | None = None, actor: UUID | None = None, id_: UUID | None = None) -> dict[str, Any]:
    return await supersede_bank_connections(
      self.session, self.owner.company_id, actor or self.owner.user_id, id_ or self.survivor_id, expected, self.new_session, preserve or []
    )

  async def state(self) -> dict[str, Any]:
    return await scalar(self.session, STATE, c=self.owner.company_id)

  async def change_accounts(self, id_: UUID, accounts: list[Any]) -> None:
    await self.session.execute(text("UPDATE bank_connections SET accounts_data = CAST(:a AS jsonb) WHERE id = :id"), {"a": json.dumps(accounts), "id": id_})

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)


def connection(state: dict[str, Any], id_: UUID) -> dict[str, Any]:
  return next(c for c in state["connections"] if c["id"] == str(id_))


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  w = World(session, owner, uuid4(), uuid4(), str(uuid4()), str(uuid4()), uuid4())
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, bank_name, provider, status, session_id, accounts_data)
       VALUES (:s, :c, :u, 'Test bank', 'seb-se', 'pending_selection', :ns, CAST(:na AS jsonb)),
              (:o, :c, :u, 'Test bank', 'seb-se', 'expired', :os, CAST(:oa AS jsonb))""",
    s=w.survivor_id,
    o=w.old_id,
    c=owner.company_id,
    u=owner.user_id,
    ns=w.new_session,
    os=w.old_session,
    na=json.dumps([NEW_ACCOUNT]),
    oa=json.dumps([OLD_ACCOUNT]),
  )
  await w.sql(
    """UPDATE bank_connections SET last_synced_at = '2026-08-01T00:00:00Z', initial_sync_completed_at = '2026-06-01T00:00:00Z',
         initial_sync_requested_from = '2026-01-01', initial_sync_returned_min_date = '2026-01-02', initial_sync_returned_max_date = '2026-05-31',
         initial_sync_lookback_days = 365, oauth_state = :st, authorization_id = 'old-auth' WHERE id = :id""",
    id=w.old_id,
    st=str(uuid4()),
  )
  await w.sql(
    """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, bank_connection_id, external_uid, is_primary, iban)
       VALUES (:id, :c, '1930', 'SEK', :b, 'old-uid', true, :iban)""",
    id=w.cash_id,
    c=owner.company_id,
    b=w.old_id,
    iban=IBAN,
  )
  await w.sql(
    """INSERT INTO transactions(company_id, user_id, currency, date, amount, description, cash_account_id, bank_connection_id)
       VALUES (:c, :u, 'SEK', '2026-06-01', -100, 'Supersession fixture', :cash, :b)""",
    c=owner.company_id,
    u=owner.user_id,
    cash=w.cash_id,
    b=w.old_id,
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


INITIAL_SYNC_COLUMNS = (
  "last_synced_at",
  "initial_sync_completed_at",
  "initial_sync_requested_from",
  "initial_sync_returned_min_date",
  "initial_sync_returned_max_date",
  "initial_sync_lookback_days",
)


class TestAtomicSupersession:
  async def test_commits_revocation_feed_metadata_both_cash_claim_releases_and_dedup_cursor_carry_as_service_role(self, w: World) -> None:
    expected = await w.token()
    before = await w.state()
    await as_service(w.session)
    result = await w.supersede(expected)
    assert result == {
      "superseded": [{"id": str(w.old_id), "session_id": w.old_session}],
      "accounts": [{**NEW_ACCOUNT, "dedup_scope": "legacy-scope"}],
      "moved_transactions": 1,
      "released_cash_accounts": 1,
    }
    after = await w.state()
    old = connection(after, w.old_id)
    assert {k: old[k] for k in ("status", "session_id", "superseded_by", "oauth_state", "authorization_id")} == {
      "status": "revoked",
      "session_id": None,
      "superseded_by": str(w.survivor_id),
      "oauth_state": None,
      "authorization_id": None,
    }
    assert isinstance(old["superseded_at"], str)
    survivor, donor = connection(after, w.survivor_id), connection(before, w.old_id)
    for column in INITIAL_SYNC_COLUMNS:
      assert survivor[column] == donor[column]
    assert after["cash"] == [{**before["cash"][0], "updated_at": after["cash"][0]["updated_at"], "bank_connection_id": None, "external_uid": None}]
    assert after["transactions"] == [
      {**before["transactions"][0], "updated_at": after["transactions"][0]["updated_at"], "bank_connection_id": str(w.survivor_id)}
    ]

  async def test_retains_posted_journals_and_transaction_anchors_while_repointing_only_the_connection_metadata(self, w: World) -> None:
    from api.bookkeeping.journal_rpc import commit_journal_entry

    entry_id = uuid4()
    await w.sql(
      """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, voucher_number)
         VALUES (:id, :c, :u, :p, '2026-06-01', 'PG supersession voucher', 'draft', 'manual', 0)""",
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
    await w.sql("UPDATE transactions SET journal_entry_id = :je WHERE cash_account_id = :cash", je=entry_id, cash=w.cash_id)
    journal = """SELECT jsonb_build_object('entry', to_jsonb(j),
                   'lines', (SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM journal_entry_lines l WHERE journal_entry_id = j.id))
                 FROM journal_entries j WHERE id = :id"""
    before = await scalar(w.session, journal, id=entry_id)
    await w.supersede(await w.token())
    assert await scalar(w.session, journal, id=entry_id) == before
    tx = (await w.state())["transactions"][0]
    assert (tx["journal_entry_id"], tx["cash_account_id"], tx["bank_connection_id"]) == (str(entry_id), str(w.cash_id), str(w.survivor_id))

  @pytest.mark.parametrize("kind", ["bank", "provider", "aggregator", "currency", "iban", "active-no-iban", "one-side-no-iban"])
  async def test_leaves_a_distinct_sibling_untouched(self, w: World, kind: str) -> None:
    if kind == "bank":
      await w.sql("UPDATE bank_connections SET bank_name = 'Another bank' WHERE id = :id", id=w.old_id)
    if kind == "provider":
      await w.sql("UPDATE bank_connections SET provider = 'another-provider' WHERE id = :id", id=w.old_id)
    if kind == "aggregator":
      # The aggregator never changes after insert: the old row is replaced by an Open Payments one.
      await w.sql("UPDATE cash_accounts SET bank_connection_id = NULL, external_uid = NULL WHERE id = :id", id=w.cash_id)
      await w.sql("UPDATE transactions SET bank_connection_id = NULL WHERE bank_connection_id = :id", id=w.old_id)
      await w.sql("DELETE FROM bank_connections WHERE id = :id", id=w.old_id)
      await w.sql(
        """INSERT INTO bank_connections(id, company_id, user_id, bank_name, provider, aggregator, bic, status, session_id, accounts_data)
           VALUES (:id, :c, :u, 'Test bank', 'seb-se', 'open_payments', 'ESSESESS', 'expired', :s, CAST(:a AS jsonb))""",
        id=w.old_id,
        c=w.owner.company_id,
        u=w.owner.user_id,
        s=w.old_session,
        a=json.dumps([OLD_ACCOUNT]),
      )
    if kind == "currency":
      await w.change_accounts(w.old_id, [{**OLD_ACCOUNT, "currency": "EUR"}])
    if kind == "iban":
      await w.change_accounts(w.old_id, [{**OLD_ACCOUNT, "iban": "SE9999"}])
    if kind in ("active-no-iban", "one-side-no-iban"):
      await w.change_accounts(w.old_id, [{**OLD_ACCOUNT, "iban": None}])
      if kind == "active-no-iban":
        await w.change_accounts(w.survivor_id, [{**NEW_ACCOUNT, "iban": None}])
        await w.sql("UPDATE bank_connections SET status = 'active' WHERE id = :id", id=w.old_id)
    before = await w.state()
    assert (await w.supersede(await w.token()))["superseded"] == []
    assert await w.state() == before

  async def test_retains_the_established_fallback_for_a_non_active_sibling_when_neither_side_has_ibans(self, w: World) -> None:
    await w.change_accounts(w.old_id, [{**OLD_ACCOUNT, "iban": None}])
    await w.change_accounts(w.survivor_id, [{**NEW_ACCOUNT, "iban": None}])
    assert (await w.supersede(await w.token()))["superseded"] == [{"id": str(w.old_id), "session_id": w.old_session}]

  async def test_matches_formatted_ibans_and_normalized_currencies(self, w: World) -> None:
    await w.change_accounts(w.old_id, [{**OLD_ACCOUNT, "iban": "se00 0000 0000 0000 0000 0061", "currency": "sek"}])
    assert len((await w.supersede(await w.token()))["superseded"]) == 1

  async def test_carries_current_observations_while_preserving_the_survivor_existing_completed_sync_state(self, w: World) -> None:
    await w.sql(
      """UPDATE bank_connections SET last_synced_at = '2026-05-01T00:00:00Z', initial_sync_completed_at = '2026-05-01T00:00:00Z',
           initial_sync_lookback_days = 90 WHERE id = :id""",
      id=w.survivor_id,
    )
    expected = await w.token()
    await w.sql("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,balance}', '765.43') WHERE id = :id", id=w.survivor_id)
    before = connection(await w.state(), w.survivor_id)
    assert (await w.supersede(expected))["accounts"][0]["balance"] == 765.43
    after = connection(await w.state(), w.survivor_id)
    for column in ("last_synced_at", "initial_sync_completed_at", "initial_sync_lookback_days"):
      assert after[column] == before[column]

  async def test_uses_the_latest_completed_donor_for_the_complete_initial_sync_tuple(self, w: World) -> None:
    second = uuid4()
    await w.sql("UPDATE bank_connections SET initial_sync_returned_min_date = '2026-01-01' WHERE id = :id", id=w.survivor_id)
    await w.sql(
      """INSERT INTO bank_connections(id, company_id, user_id, status, bank_name, provider, session_id, accounts_data, initial_sync_completed_at,
           initial_sync_requested_from, initial_sync_lookback_days)
         VALUES (:id, :c, :u, 'expired', 'Test bank', 'seb-se', :s, CAST(:a AS jsonb), '2026-09-01T00:00:00Z', '2026-08-01', 30)""",
      id=second,
      c=w.owner.company_id,
      u=w.owner.user_id,
      s=str(uuid4()),
      a=json.dumps([OLD_ACCOUNT]),
    )
    assert len((await w.supersede(await w.token()))["superseded"]) == 2
    survivor = connection(await w.state(), w.survivor_id)
    assert (survivor["initial_sync_requested_from"], survivor["initial_sync_lookback_days"], survivor["initial_sync_returned_min_date"]) == (
      "2026-08-01",
      30,
      None,
    )

  @pytest.mark.parametrize("kind", ["explicit-protected", "newer-custom"])
  async def test_preserves_a_survivor_dedup_scope(self, w: World, kind: str) -> None:
    if kind == "newer-custom":
      await w.change_accounts(w.survivor_id, [{**NEW_ACCOUNT, "dedup_scope": "current-scope"}])
    result = await w.supersede(await w.token(), ["new-uid"] if kind == "explicit-protected" else [])
    assert result["accounts"][0]["dedup_scope"] == ("current-scope" if kind == "newer-custom" else IBAN)

  async def test_keeps_separate_dedup_scopes_for_two_currencies_sharing_an_iban(self, w: World) -> None:
    await w.change_accounts(w.old_id, [OLD_ACCOUNT, {**OLD_ACCOUNT, "uid": "old-eur", "currency": "EUR", "dedup_scope": "eur-scope"}])
    await w.change_accounts(w.survivor_id, [NEW_ACCOUNT, {**NEW_ACCOUNT, "uid": "new-eur", "currency": "EUR"}])
    assert [a["dedup_scope"] for a in (await w.supersede(await w.token()))["accounts"]] == ["legacy-scope", "eur-scope"]

  async def test_refuses_scope_protection_for_an_account_absent_from_the_current_session(self, w: World) -> None:
    assert (await refusal(w.session, w.supersede(await w.token(), ["unknown-uid"]))).code == "22023"

  async def test_denies_a_viewer_even_through_the_service_client(self, w: World) -> None:
    await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c", c=w.owner.company_id)
    await as_service(w.session)
    assert (await refusal(w.session, w.supersede(await w.token()))).code == "42501"

  async def test_refuses_conflicting_donor_scopes_atomically(self, w: World) -> None:
    await w.change_accounts(w.old_id, [OLD_ACCOUNT, {**OLD_ACCOUNT, "uid": "other-uid", "dedup_scope": "different-scope"}])
    before = await w.state()
    expected = await w.token()
    refused = await refusal(w.session, w.supersede(expected))
    assert (refused.code, refused.message) == ("PT409", "BANK_SUPERSEDE_SCOPE_AMBIGUOUS")
    assert await w.state() == before

  async def test_repoints_more_than_one_postgrest_page_in_the_same_transaction(self, w: World) -> None:
    await w.sql(
      """INSERT INTO transactions(company_id, user_id, currency, date, amount, description, cash_account_id, bank_connection_id)
         SELECT :c, :u, 'SEK', '2026-06-01', -1, 'Supersession bulk fixture', :cash, :b FROM generate_series(1, 1001)""",
      c=w.owner.company_id,
      u=w.owner.user_id,
      cash=w.cash_id,
      b=w.old_id,
    )
    assert (await w.supersede(await w.token()))["moved_transactions"] == 1002
    assert await scalar(w.session, "SELECT count(*) FROM transactions WHERE bank_connection_id = :b", b=w.old_id) == 0

  async def test_is_idempotent_once_every_eligible_sibling_is_parked(self, w: World) -> None:
    await w.supersede(await w.token())
    before = await w.state()
    assert (await w.supersede(await w.token()))["superseded"] == []
    assert await w.state() == before

  @pytest.mark.parametrize("name", ["anon", "authenticated"])
  async def test_denies_the_role(self, w: World, name: str) -> None:
    # The service-role-only EXECUTE grant: no SQL function of that name is left for a database caller to execute.
    functions = "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.proname = :name"
    assert await scalar(w.session, functions, name="supersede_bank_connections") == 0

  async def test_denies_an_unknown_service_actor(self, w: World) -> None:
    assert (await refusal(w.session, w.supersede(await w.token(), [], uuid4()))).code == "42501"

  async def test_returns_a_tenant_scoped_missing_connection_error(self, w: World) -> None:
    assert (await refusal(w.session, w.supersede(await w.token(), [], w.owner.user_id, uuid4()))).code == "P0002"

  async def test_refuses_a_changed_sibling_before_any_writes(self, w: World) -> None:
    expected = await w.token()
    await w.sql("UPDATE bank_connections SET session_id = :s WHERE id = :id", s=str(uuid4()), id=w.old_id)
    assert (await refusal(w.session, w.supersede(expected))).code == "PT409"

  async def test_refuses_a_survivor_that_was_disconnected_before_execution(self, w: World) -> None:
    await w.sql("UPDATE bank_connections SET status = 'revoked' WHERE id = :id", id=w.survivor_id)
    assert (await refusal(w.session, w.supersede(await w.token()))).code == "PT409"


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_supersede") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_supersede") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


class TestSupersessionRacesAndLateRollback:
  async def test_rolls_back_repointing_and_cash_release_when_the_later_session_change_is_busy(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      w = base.on(client)
      expected = await w.token()
      before = await w.state()
      await other.execute(text("SELECT lock_bank_provider_session('enablebanking', :s)"), {"s": base.old_session})
      refused = await refusal(client, w.supersede(expected))
      assert (refused.code, refused.message) == ("PT409", "BANK_SESSION_BUSY")
      assert await w.state() == before
      await other.rollback()
      await client.rollback()

  async def test_waits_company_first_then_rejects_an_intervening_renewal_without_owning_transaction_rows_early(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      expected = await base.on(client).token()
      await client.commit()
      await base.on(client).sql("UPDATE bank_connections SET session_id = :s WHERE id = :id", s=str(uuid4()), id=base.old_id)
      await statement_timeout(other, "8s")
      pid = await backend_pid(other)
      pending = asyncio.create_task(base.on(other).supersede(expected))
      await wait_blocked(scratch_engine, pid)
      await client.execute(text("SELECT 1 FROM transactions WHERE company_id = :c FOR UPDATE NOWAIT"), {"c": base.owner.company_id})
      await client.commit()
      assert (await pending_refusal(pending)).code == "PT409"
      await other.rollback()
