"""Port of tests/pg/bank-sync-result.pg.test.ts (17): the persist_bank_sync_result and persist_bank_sync_failure RPCs
(api.transactions.bank_sync), against the kept configuration-writer and bank-booking guards.

The SQL ran SECURITY INVOKER under RLS. Fortknox drops RLS (PLAN 4.2): the caller's company comes from its request
context, so the outsider of "enforces authenticated tenant scoping" persists against the outsider's own company (the
release-reversed-entry-transactions precedent) and gets the same `not_found`. Its anonymous half is not here: there
is no anonymous database caller (PLAN 4.1 step 4). The five races run on a scratch database of this module's own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.cash_accounts.twin_repair import plan_cash_account_twins
from api.tests.banking.pg_world import as_service, as_user, backend_pid, bank_configuration_token, refusal, scalar, scratch_engine_for, subset, wait_blocked
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.transactions.bank_sync import persist_bank_sync_failure, persist_bank_sync_result_rpc
from api.transactions.ingest_route import resolve_bank_ingest_route_rpc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

SESSION = "pg-sync-session"
START = "2026-01-02T10:00:00Z"
COMPLETED = "2026-01-02T10:01:00Z"
LATER_START = "2026-01-02T10:02:00Z"
LATER_COMPLETED = "2026-01-02T10:03:00Z"
ACCOUNT: dict[str, Any] = {"uid": "pg-sync-uid", "ledger_account": "1930", "enabled": True, "currency": "SEK"}
OBSERVED: dict[str, Any] = {"uid": ACCOUNT["uid"], "balance": 25, "balance_updated_at": COMPLETED}


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  outsider: Seeded
  connection_id: UUID
  cash_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.outsider, self.connection_id, self.cash_id)

  async def persist(
    self,
    patches: list[dict[str, Any]] | None = None,
    *,
    session: str = SESSION,
    company: UUID | None = None,
    start: str = START,
    completed: str = COMPLETED,
    initial: dict[str, Any] | None = None,
  ) -> dict[str, Any]:
    patches = patches if patches is not None else [{"uid": ACCOUNT["uid"], "balance": 25, "balance_updated_at": COMPLETED}]
    return await persist_bank_sync_result_rpc(
      self.session, company or self.owner.company_id, self.connection_id, session, start, completed, json.loads(json.dumps(patches)), initial
    )

  async def fail(self, *, session: str = SESSION, start: str = START) -> bool:
    return await persist_bank_sync_failure(
      self.session,
      {
        "companyId": self.owner.company_id,
        "connectionId": self.connection_id,
        "sessionId": session,
        "startedAt": start,
        "status": "expired",
        "message": "test failure",
      },
    )

  async def state(self) -> dict[str, Any]:
    row = (
      await self.session.execute(
        text("""SELECT accounts_data, status, last_synced_at, sync_result_started_at, initial_sync_completed_at, initial_sync_lookback_days
                 FROM bank_connections WHERE id = :id"""),
        {"id": self.connection_id},
      )
    ).mappings()
    return dict(row.one())

  async def balance(self) -> Any:
    return await scalar(self.session, "SELECT balance FROM cash_accounts WHERE id = :id", id=self.cash_id)

  async def reference(self) -> dict[str, Any]:
    row = await self.session.execute(text("SELECT balance, balance_updated_at, balance_reference FROM cash_accounts WHERE id = :id"), {"id": self.cash_id})
    return dict(row.mappings().one())

  async def set_accounts(self, accounts: list[Any]) -> None:
    await self.session.execute(
      text("UPDATE bank_connections SET accounts_data = CAST(:a AS jsonb) WHERE id = :id"), {"a": json.dumps(accounts), "id": self.connection_id}
    )


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  outsider = await seed_company(session)
  connection_id, cash_id = uuid4(), uuid4()
  await session.execute(
    text("""INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
            VALUES (:id, :c, :u, :s, 'active', CAST(:a AS jsonb))"""),
    {
      "id": connection_id,
      "c": owner.company_id,
      "u": owner.user_id,
      "s": SESSION,
      "a": json.dumps([ACCOUNT, {"uid": "disabled", "enabled": False}]),
    },
  )
  await session.execute(
    text("""INSERT INTO cash_accounts(id, company_id, ledger_account, currency, source, bank_connection_id, external_uid)
            VALUES (:id, :c, '1930', 'SEK', 'enable_banking', :b, :u)"""),
    {"id": cash_id, "c": owner.company_id, "b": connection_id, "u": ACCOUNT["uid"]},
  )
  return World(session, owner, outsider, connection_id, cash_id)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestBankSyncResultPersistence:
  async def test_preserves_a_changed_route_selection_and_other_accounts_while_atomically_updating_balances(self, w: World) -> None:
    await w.set_accounts([{**ACCOUNT, "ledger_account": "1931", "enabled": False, "name": "Current name"}, {"uid": "disabled", "enabled": False}])
    assert await w.persist([{**ACCOUNT, "balance": 25, "available_balance": None, "balance_updated_at": COMPLETED}]) == {"applied": True, "account_count": 1}
    accounts = (await w.state())["accounts_data"]
    assert subset(accounts[0], {"ledger_account": "1931", "enabled": False, "name": "Current name", "balance": 25, "available_balance": None})
    assert accounts[1] == {"uid": "disabled", "enabled": False}
    row = (await w.session.execute(text("SELECT balance, available_balance FROM cash_accounts WHERE id = :id"), {"id": w.cash_id})).one()
    assert (row[0], row[1]) == (Decimal("25"), None)

  @pytest.mark.parametrize("reason", ["session_changed", "accounts_changed", "connection_inactive", "not_found"])
  async def test_rejects_without_advancing_the_cursor(self, w: World, reason: str) -> None:
    if reason == "session_changed":
      await w.session.execute(text("UPDATE bank_connections SET session_id = 'renewed' WHERE id = :id"), {"id": w.connection_id})
    if reason == "accounts_changed":
      await w.set_accounts([])
    if reason == "connection_inactive":
      await w.session.execute(text("UPDATE bank_connections SET status = 'revoked' WHERE id = :id"), {"id": w.connection_id})
    before = await w.state()
    assert await w.persist(company=w.outsider.company_id if reason == "not_found" else None) == {"applied": False, "reason": reason}
    assert await w.state() == before

  async def test_rejects_an_older_completed_attempt_and_preserves_the_newer_result(self, w: World) -> None:
    await w.persist(start="2026-01-02T10:02:00Z", completed="2026-01-02T10:03:00Z")
    before = await w.state()
    assert await w.persist() == {"applied": False, "reason": "newer_result_exists"}
    assert await w.state() == before
    assert await w.fail() is False

  async def test_does_not_regress_a_newer_balance_even_if_the_attempt_started_later(self, w: World) -> None:
    await w.persist([{"uid": ACCOUNT["uid"], "balance": 80, "balance_updated_at": "2026-01-02T10:03:00Z"}], completed="2026-01-02T10:03:00Z")
    await w.persist(start="2026-01-02T10:04:00Z", completed="2026-01-02T10:05:00Z")
    assert (await w.state())["accounts_data"][0]["balance"] == 80
    assert await w.balance() == Decimal("80")

  async def test_stores_the_banks_day_and_type_on_the_cash_account_stamped_with_its_time(self, w: World) -> None:
    await w.persist([{**OBSERVED, "balance_reference": {"date": "2026-01-01", "type": "closingBooked"}}])
    stored = await w.reference()
    assert subset(stored["balance_reference"], {"date": "2026-01-01", "type": "closingBooked"})
    assert datetime.fromisoformat(stored["balance_reference"]["fetched_at"]) == stored["balance_updated_at"]
    assert "balance_reference" not in (await w.state())["accounts_data"][0]
    # A sync that skipped the refresh sends the same observation without its day, and keeps it.
    await w.persist([OBSERVED], start=LATER_START, completed=LATER_COMPLETED)
    assert (await w.reference())["balance_reference"] == stored["balance_reference"]

  async def test_counts_the_day_as_part_of_the_observation_the_configuration_token_and_twin_plan_stay_put(self, w: World) -> None:
    async def snapshot() -> tuple[str, str]:
      plan = await plan_cash_account_twins(w.session, w.owner.company_id)
      return await bank_configuration_token(w.session, w.owner.company_id), plan["fingerprint"]

    before = await snapshot()
    await w.persist([{**OBSERVED, "balance_reference": {"date": "2026-01-01", "type": "closingBooked"}}])
    assert subset((await w.reference())["balance_reference"], {"date": "2026-01-01"})
    assert await snapshot() == before

  @pytest.mark.parametrize(
    "patch",
    [
      {},
      {"balance_reference": None},
      {"balance_reference": {"date": "2026-02-30", "type": "closingBooked"}},
      {"balance_reference": {"date": "2026-01-02T00:00:00Z", "type": "closingBooked"}},
      {"balance_reference": "2026-01-02"},
      # The port parses the day in Python, so the forms Postgres refuses are pinned too.
      {"balance_reference": {"date": "1899-01-01"}},
      {"balance_reference": {"date": "20260101"}},
    ],
    ids=["no reference", "a null reference", "an impossible day", "a timestamp", "a bare string", "a day before 1900", "a compact day"],
  )
  async def test_a_newer_balance_lands_and_clears_the_old_day_with(self, w: World, patch: dict[str, Any]) -> None:
    await w.persist([{**OBSERVED, "balance_reference": {"date": "2026-01-01", "type": "CLBD"}}])
    await w.persist([{"uid": ACCOUNT["uid"], "balance": 30, "balance_updated_at": LATER_COMPLETED, **patch}], start=LATER_START, completed=LATER_COMPLETED)
    assert subset(await w.reference(), {"balance": Decimal("30"), "balance_reference": None})

  async def test_keeps_the_day_without_a_type_and_stores_no_day_for_an_observation_without_a_balance(self, w: World) -> None:
    await w.persist([{**OBSERVED, "balance_reference": {"date": "2024-02-29", "type": ""}}])
    assert subset((await w.reference())["balance_reference"], {"date": "2024-02-29", "type": None})
    await w.persist(
      [{"uid": ACCOUNT["uid"], "balance_updated_at": LATER_COMPLETED, "balance_reference": {"date": "2026-01-02", "type": "CLBD"}}],
      start=LATER_START,
      completed=LATER_COMPLETED,
    )
    assert subset(await w.reference(), {"balance": Decimal("25"), "balance_reference": None})

  async def test_rolls_back_the_first_balance_write_when_a_later_account_observation_fails(self, w: World) -> None:
    await w.set_accounts([ACCOUNT, {"uid": "disabled", "dedup_scope": "fixed"}])
    before = await w.state()
    refused = await refusal(
      w.session,
      w.persist([{"uid": ACCOUNT["uid"], "balance": 25, "balance_updated_at": COMPLETED}, {"uid": "disabled", "dedup_scope": "different"}]),
    )
    assert refused.code == "PT409"
    assert await w.state() == before
    assert await w.balance() is None

  async def test_keeps_the_first_completed_backfill_and_widest_verified_history(self, w: World) -> None:
    await w.persist(
      [{"uid": ACCOUNT["uid"], "accepted_history_days": 90, "dedup_scope": "fixed"}],
      initial={"requested_from": "2025-10-04", "returned_min": None, "returned_max": None, "lookback_days": 90},
    )
    await w.persist(
      [{"uid": ACCOUNT["uid"], "accepted_history_days": 7, "dedup_scope": "fixed"}],
      start=COMPLETED,
      completed="2026-01-02T10:02:00Z",
      initial={"requested_from": "2025-12-26", "returned_min": None, "returned_max": None, "lookback_days": 7},
    )
    state = await w.state()
    assert state["initial_sync_lookback_days"] == 90
    assert subset(state["accounts_data"][0], {"accepted_history_days": 90, "dedup_scope": "fixed"})
    assert len(state["accounts_data"]) == 2

  # The sync paths store the picker advice on an ACTIVE row when the route guard refuses a drifted ledger
  # (BANK_INGEST_ROUTE_UNRESOLVED). That write must not count as a configuration change (the picker's token would go
  # stale and its save would be refused), and the next successful sync must clear it.
  async def test_carries_the_route_advice_on_an_active_row_without_touching_configuration_and_clears_it_on_success(self, w: World) -> None:
    await w.set_accounts([{**ACCOUNT, "ledger_account": "1931"}, {"uid": "disabled", "enabled": False}])
    refused = await refusal(w.session, resolve_bank_ingest_route_rpc(w.session, w.owner.company_id, w.connection_id, ACCOUNT["uid"], "SEK"))
    assert (refused.code, refused.message) == ("PT409", "BANK_INGEST_ROUTE_UNRESOLVED")

    before = await bank_configuration_token(w.session, w.owner.company_id)
    await w.session.execute(
      text("""UPDATE bank_connections SET error_message = 'advice' WHERE id = :id AND company_id = :c
              AND status IN ('active', 'error') AND superseded_by IS NULL"""),
      {"id": w.connection_id, "c": w.owner.company_id},
    )
    assert await bank_configuration_token(w.session, w.owner.company_id) == before
    stored = (await w.session.execute(text("SELECT status, error_message FROM bank_connections WHERE id = :id"), {"id": w.connection_id})).one()
    assert tuple(stored) == ("active", "advice")

    assert await w.persist() == {"applied": True, "account_count": 1}
    cleared = (await w.session.execute(text("SELECT status, error_message FROM bank_connections WHERE id = :id"), {"id": w.connection_id})).one()
    assert tuple(cleared) == ("active", None)

  async def test_does_not_let_an_old_session_failure_expire_a_renewed_connection(self, w: World) -> None:
    assert await w.fail(session="old-session") is False
    assert (await w.state())["status"] == "active"
    assert await w.fail() is True
    assert (await w.state())["status"] == "expired"
    assert (await w.state())["last_synced_at"] is None

  async def test_enforces_authenticated_tenant_scoping(self, w: World) -> None:
    # The outsider's request context carries the outsider's company: the owner's connection is not found there.
    await as_user(w.session, w.outsider.user_id, w.outsider.company_id)
    assert await w.persist(company=w.outsider.company_id) == {"applied": False, "reason": "not_found"}

  @pytest.mark.parametrize("role", ["authenticated", "service_role"])
  async def test_allows_the_intended_caller(self, w: World, role: str) -> None:
    if role == "authenticated":
      await as_user(w.session, w.owner.user_id, w.owner.company_id)
    else:
      await as_service(w.session)
    assert await w.persist() == {"applied": True, "account_count": 1}
    assert await w.fail(start="2026-01-02T10:02:00Z") is True


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_sync_result") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_sync_result") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


class TestBankSyncAndConfigurationConcurrency:
  @pytest.mark.parametrize("ordering", ["balance-first", "posting-first"])
  async def test_serializes_a_balance_refresh_with_bank_posting(self, scratch_engine: AsyncEngine, ordering: str) -> None:
    base = await committed_world(scratch_engine)
    tx_id, entry_id = uuid4(), uuid4()
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      await seed.execute(
        text("""INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id)
                VALUES (:id, :c, :u, '2026-01-02', -25, 'SEK', 'Balance/posting race', :cash)"""),
        {"id": tx_id, "c": base.owner.company_id, "u": base.owner.user_id, "cash": base.cash_id},
      )
      context = [
        {
          "transaction_id": str(tx_id),
          "cash_account_id": str(base.cash_id),
          "settlement_account": "1930",
          "date": "2026-01-02",
          "amount": -25,
          "currency": "SEK",
        }
      ]
      await seed.execute(
        text("""INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description, source_type,
                  source_id, status, bank_booking_context)
                VALUES (:id, :c, :u, :p, 0, '2026-01-02', 'Balance/posting race', 'bank_transaction', :tx, 'draft', CAST(:ctx AS jsonb))"""),
        {
          "id": entry_id,
          "c": base.owner.company_id,
          "u": base.owner.user_id,
          "p": base.owner.fiscal_period_id,
          "tx": tx_id,
          "ctx": json.dumps(context),
        },
      )
      await seed.execute(
        text("""INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount)
                VALUES (:id, '1930', 0, 25), (:id, '2999', 25, 0)"""),
        {"id": entry_id},
      )
      await seed.commit()
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      if ordering == "balance-first":
        await base.on(client).persist()
        pending = asyncio.create_task(commit_journal_entry(other, base.owner.company_id, entry_id))
      else:
        await commit_journal_entry(client, base.owner.company_id, entry_id)
        pending = asyncio.create_task(base.on(other).persist())
      waiting = asyncio.create_task(wait_blocked(scratch_engine, pid))
      done, _ = await asyncio.wait({waiting, pending}, return_when=asyncio.FIRST_COMPLETED)
      assert waiting in done and pending not in done, "Competing operation finished before the first writer released its locks"
      await waiting
      await client.rollback()
      await pending
      if ordering == "balance-first":
        assert await scalar(other, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"
      else:
        assert await scalar(other, "SELECT balance FROM cash_accounts WHERE id = :id", id=base.cash_id) == Decimal("25")
      await other.rollback()

  @pytest.mark.parametrize("ordering", ["config-first", "sync-first"])
  async def test_keeps_the_current_route(self, scratch_engine: AsyncEngine, ordering: str) -> None:
    base = await committed_world(scratch_engine)
    change = text("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '\"1931\"') WHERE id = :id")
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      if ordering == "config-first":
        await client.execute(change, {"id": base.connection_id})
        pending = asyncio.create_task(base.on(other).persist())
      else:
        await base.on(client).persist()
        pending = asyncio.create_task(other.execute(change, {"id": base.connection_id}))
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      await pending
      await other.commit()
      assert subset((await base.on(client).state())["accounts_data"][0], {"ledger_account": "1931", "balance": 25})

  async def test_writes_a_balance_with_its_day_without_the_company_lock_that_configuration_writes_need(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await client.execute(text("SELECT id FROM companies WHERE id = :c FOR NO KEY UPDATE"), {"c": base.owner.company_id})
      await other.execute(
        text("""UPDATE cash_accounts SET balance = 7, balance_updated_at = CAST(CAST(:at AS text) AS timestamptz),
                  balance_reference = jsonb_build_object('date', '2026-01-01', 'type', 'closingBooked', 'fetched_at', CAST(CAST(:at AS text) AS timestamptz))
                 WHERE id = :id"""),
        {"at": COMPLETED, "id": base.cash_id},
      )
      refused = await refusal(other, other.execute(text("UPDATE cash_accounts SET is_primary = true WHERE id = :id"), {"id": base.cash_id}))
      assert refused.code == "PT409"
      assert "CASH_ACCOUNT_OPERATION_BUSY" in refused.message
      await client.rollback()
      await other.rollback()
