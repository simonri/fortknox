"""Port of tests/pg/bank-ingest-route.pg.test.ts (16): the resolve_bank_ingest_route, insert_bank_transaction and
bind_bank_transaction RPCs (api.open_banking.ingest_route), with the kept bank-anchor guards behind the adoption.

The SQL ran SECURITY INVOKER under RLS. Fortknox drops RLS (PLAN 4.2): the unrelated-company caller of "denies
anonymous and unrelated-company access" sends its own company (its request context's), where the connection does not
exist, and gets the same PT409. Its anonymous half is not here: there is no anonymous database caller (PLAN 4.1 step
4; DECISIONS banking.tests.01). The two races run on a scratch database of this module's own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.open_banking.ingest_route import bind_bank_transaction_rpc, insert_bank_transaction_rpc, resolve_bank_ingest_route_rpc
from api.tests.banking.pg_world import as_service, as_user, backend_pid, pending_refusal, refusal, rows, scalar, scratch_engine_for, subset, wait_blocked
from api.tests.fixtures.full_raw_transaction import full_raw_transaction
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_posted_journal_entry, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

UID = "pg-bank-ingest-uid"
ACCOUNT: dict[str, Any] = {"uid": UID, "currency": "SEK", "ledger_account": "1930", "enabled": True, "iban": "SE0000000000000000000001"}


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  matching_voucher: UUID
  connection_id: UUID
  cash_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.matching_voucher, self.connection_id, self.cash_id)

  async def route(self, company: UUID | None = None) -> dict[str, Any]:
    return await resolve_bank_ingest_route_rpc(self.session, company or self.owner.company_id, self.connection_id, UID, "SEK")

  async def insert(self, snapshot: dict[str, Any], company: UUID | None = None, **extra: Any) -> dict[str, Any]:
    payload = {"external_id": str(uuid4()), "date": "2026-01-02", "amount": -25, "currency": "SEK", "description": "PG bank route test", **extra}
    return await insert_bank_transaction_rpc(
      self.session, company or self.owner.company_id, self.owner.user_id, self.connection_id, UID, "SEK", snapshot.get("token"), payload
    )

  async def change_ledger(self) -> None:
    await self.session.execute(
      text("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '\"1931\"') WHERE id = :id"),
      {"id": self.connection_id},
    )
    await self.session.execute(text("UPDATE cash_accounts SET ledger_account = '1931' WHERE id = :id"), {"id": self.cash_id})

  async def manual_transaction(self, journal_entry_id: UUID | None = None) -> UUID:
    tx = uuid4()
    await self.session.execute(
      text("""INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, import_source, journal_entry_id)
              VALUES (:id, :c, :u, '2026-01-02', -25, 'SEK', 'PG manual source', 'manual', :je)"""),
      {"id": tx, "c": self.owner.company_id, "u": self.owner.user_id, "je": journal_entry_id},
    )
    return tx

  async def bind(self, tx: UUID, snapshot: dict[str, Any]) -> str:
    return await bind_bank_transaction_rpc(self.session, self.owner.company_id, self.connection_id, UID, "SEK", snapshot.get("token"), tx, "2026-01-02", -25)

  async def cash_of(self, tx: UUID) -> Any:
    return await scalar(self.session, "SELECT cash_account_id FROM transactions WHERE id = :id", id=tx)


async def seed_owner(session: AsyncSession) -> tuple[Seeded, UUID]:
  owner = await seed_company(session)
  voucher = await insert_posted_journal_entry(session, owner, voucher_number=0, entry_date=date(2026, 1, 2), lines=[Line("1930", 0, 25), Line("2999", 25, 0)])
  return owner, voucher


async def set_up(session: AsyncSession, owner: Seeded, voucher: UUID) -> World:
  connection_id, cash_id = uuid4(), uuid4()
  await session.execute(
    text("""INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
            VALUES (:id, :c, :u, 'pg-bank-session', 'active', CAST(:a AS jsonb))"""),
    {"id": connection_id, "c": owner.company_id, "u": owner.user_id, "a": json.dumps([ACCOUNT])},
  )
  await session.execute(
    text("""INSERT INTO cash_accounts(id, company_id, ledger_account, currency, source, bank_connection_id, external_uid, iban, enabled)
            VALUES (:id, :c, '1930', 'SEK', 'enable_banking', :b, :u, :iban, true)"""),
    {"id": cash_id, "c": owner.company_id, "b": connection_id, "u": UID, "iban": ACCOUNT["iban"]},
  )
  return World(session, owner, voucher, connection_id, cash_id)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner, voucher = await seed_owner(session)
  return await set_up(session, owner, voucher)


class TestBankAdoptionOfAnExistingManualTransaction:
  async def test_binds_an_unbound_manual_row_through_the_verified_route(self, w: World) -> None:
    tx = await w.manual_transaction()
    assert await w.bind(tx, await w.route()) == str(w.cash_id)
    assert await w.cash_of(tx) == w.cash_id

  async def test_preserves_a_matching_posted_anchor_while_adopting_the_row(self, w: World) -> None:
    tx = await w.manual_transaction(w.matching_voucher)
    assert await w.bind(tx, await w.route()) == str(w.cash_id)
    assert await scalar(w.session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx) == w.matching_voucher

  async def test_rejects_an_anchor_on_another_ledger_after_reading_the_locked_transaction(self, w: World) -> None:
    tx = await w.manual_transaction(w.matching_voucher)
    await w.change_ledger()
    refused = await refusal(w.session, w.bind(tx, await w.route()))
    assert (refused.code, refused.message) == ("PT409", "BANK_INGEST_ADOPTION_ANCHOR_CHANGED")

  @pytest.mark.parametrize("scenario", ["same", "changed", "both-ledgers"])
  async def test_checks_a_posted_bank_origin_before_adoption(self, w: World, scenario: str) -> None:
    tx = await w.manual_transaction()
    entry_id = uuid4()
    context = [{"transaction_id": str(tx), "cash_account_id": None, "settlement_account": "1930", "date": "2026-01-02", "amount": -25, "currency": "SEK"}]
    await w.session.execute(
      text("""INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description, source_type, status,
                bank_booking_context)
              VALUES (:id, :c, :u, :p, 0, '2026-01-02', 'PG adoption origin', 'manual', 'draft', CAST(:ctx AS jsonb))"""),
      {"id": entry_id, "c": w.owner.company_id, "u": w.owner.user_id, "p": w.owner.fiscal_period_id, "ctx": json.dumps(context)},
    )
    lines = "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, :bank, 0, 25), (:id, '2999', 25, 0)"
    await w.session.execute(text(lines), {"id": entry_id, "bank": "1930"})
    if scenario == "both-ledgers":
      await w.session.execute(text(lines), {"id": entry_id, "bank": "1931"})
    await commit_journal_entry(w.session, w.owner.company_id, entry_id)
    if scenario == "same":
      assert await w.bind(tx, await w.route()) == str(w.cash_id)
    else:
      await w.change_ledger()
      refused = await refusal(w.session, w.bind(tx, await w.route()))
      assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")
      assert await w.cash_of(tx) is None
    entry = (await w.session.execute(text("SELECT status, bank_booking_context FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    assert (entry[0], entry[1]) == ("posted", context)

  async def test_rejects_a_concurrent_edit_to_the_matched_amount(self, w: World) -> None:
    tx = await w.manual_transaction()
    await w.session.execute(text("UPDATE transactions SET amount = -50 WHERE id = :id"), {"id": tx})
    refused = await refusal(w.session, w.bind(tx, await w.route()))
    assert (refused.code, refused.message) == ("PT409", "BANK_INGEST_ADOPTION_CHANGED")

  async def test_rejects_a_route_change_between_the_match_and_its_adoption(self, w: World) -> None:
    tx = await w.manual_transaction()
    snapshot = await w.route()
    await w.change_ledger()
    refused = await refusal(w.session, w.bind(tx, snapshot))
    assert (refused.code, refused.message) == ("PT409", "BANK_INGEST_ROUTE_CHANGED")


class TestBankIngestRouteBoundary:
  async def test_binds_the_current_uid_to_its_cash_account_and_ignores_injected_company_destination_and_booking_fields(self, w: World) -> None:
    snapshot = await w.route()
    assert subset(snapshot, {"cashAccountId": str(w.cash_id), "ledgerAccount": "1930", "connectionId": str(w.connection_id), "accountUid": UID})
    tx = await w.insert(
      snapshot,
      cash_account_id=str(uuid4()),
      company_id=str(uuid4()),
      user_id=str(uuid4()),
      journal_entry_id=str(uuid4()),
      invoice_id=str(uuid4()),
      is_ignored=True,
      import_source="manual",
    )
    assert subset(
      {k: (str(v) if isinstance(v, UUID) else v) for k, v in tx.items()},
      {
        "company_id": str(w.owner.company_id),
        "user_id": str(w.owner.user_id),
        "cash_account_id": str(w.cash_id),
        "bank_connection_id": str(w.connection_id),
        "journal_entry_id": None,
        "invoice_id": None,
        "is_ignored": False,
        "import_source": "enable_banking",
      },
    )

  # Root-cause guard, second half: the payload ingest builds from a full bank row (first half in test_ingest_pipeline.py)
  # comes back from the database whole.
  async def test_stores_every_source_field_of_a_full_bank_row(self, w: World) -> None:
    document = await insert_document(w.session, w.owner, None)
    sent = dict(full_raw_transaction(bank_connection_id=str(w.connection_id), raw_document_id=str(document)))
    # `parts` is no column: the split goes to bank_transaction_parts.
    del sent["parts"]
    tx = await w.insert(await w.route(), **json.loads(json.dumps(sent, default=float)))
    stored = {k: str(v) if isinstance(v, UUID | date) else v for k, v in tx.items()}
    assert {k: stored[k] for k in sent} == sent

  async def test_refuses_a_raw_document_of_another_company(self, w: World) -> None:
    foreign = await insert_document(w.session, await seed_company(w.session), None)
    assert (await refusal(w.session, w.insert(await w.route(), raw_document_id=str(foreign)))).code == "22023"

  async def test_rejects_a_routing_change_after_fetch_without_inserting_an_unbound_row(self, w: World) -> None:
    snapshot = await w.route()
    await w.change_ledger()
    refused = await refusal(w.session, w.insert(snapshot))
    assert (refused.code, refused.message) == ("PT409", "BANK_INGEST_ROUTE_CHANGED")
    assert await scalar(w.session, "SELECT count(*) FROM transactions WHERE bank_connection_id = :b", b=w.connection_id) == 0
    assert (await w.insert(await w.route()))["cash_account_id"] == w.cash_id

  @pytest.mark.parametrize("change", ["session", "selection", "retirement", "currency", "identity", "compatibility"])
  async def test_rejects_a_changed(self, w: World, change: str) -> None:
    snapshot = await w.route()
    statements = {
      "session": "UPDATE bank_connections SET session_id = 'new-session' WHERE id = :conn",
      "selection": "UPDATE cash_accounts SET enabled = false WHERE id = :cash",
      "retirement": "DELETE FROM cash_accounts WHERE id = :cash",
      "currency": "UPDATE cash_accounts SET currency = 'EUR' WHERE id = :cash",
      "identity": "UPDATE cash_accounts SET iban = 'SE0000000000000000000002' WHERE id = :cash",
      "compatibility": "UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,ledger_account}', '\"1939\"') WHERE id = :conn",
    }
    await w.session.execute(text(statements[change]), {"conn": w.connection_id, "cash": w.cash_id})
    assert (await refusal(w.session, w.insert(snapshot))).code == "PT409"

  async def test_a_blank_iban_routes_as_a_missing_one(self, w: World) -> None:
    await w.session.execute(text("UPDATE bank_connections SET accounts_data = accounts_data #- '{0,iban}' WHERE id = :id"), {"id": w.connection_id})
    tokens = []
    for iban in (None, "  "):
      await w.session.execute(text("UPDATE cash_accounts SET iban = :iban WHERE id = :id"), {"iban": iban, "id": w.cash_id})
      tokens.append((await w.route())["token"])
    assert tokens[0] == tokens[1]

  async def test_allows_a_balance_only_update_without_invalidating_the_fetched_route(self, w: World) -> None:
    snapshot = await w.route()
    await w.session.execute(text("UPDATE cash_accounts SET balance = 100, balance_updated_at = now() WHERE id = :id"), {"id": w.cash_id})
    await w.session.execute(
      text("UPDATE bank_connections SET accounts_data = jsonb_set(accounts_data, '{0,balance}', '100') WHERE id = :id"), {"id": w.connection_id}
    )
    assert (await w.route())["token"] == snapshot["token"]
    assert (await w.insert(snapshot))["cash_account_id"] == w.cash_id

  async def test_rejects_a_source_transaction_in_a_different_currency(self, w: World) -> None:
    assert (await refusal(w.session, w.insert(await w.route(), currency="EUR"))).code == "22023"

  async def test_denies_unrelated_company_access(self, w: World) -> None:
    snapshot = await w.route()
    outsider = await seed_company(w.session)
    await as_user(w.session, outsider.user_id, outsider.company_id)
    assert (await refusal(w.session, w.insert(snapshot, company=outsider.company_id))).code == "PT409"

  @pytest.mark.parametrize("role", ["authenticated", "service_role"])
  async def test_accepts_a_checked_insert(self, w: World, role: str) -> None:
    if role == "authenticated":
      await as_user(w.session, w.owner.user_id, w.owner.company_id)
    else:
      await as_service(w.session)
    assert (await w.insert(await w.route()))["cash_account_id"] == w.cash_id


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_ingest_route") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_ingest_route") as engine:
    yield engine


class TestBankInsertAndRouteConcurrency:
  @pytest.mark.parametrize("ordering", ["route-first", "insert-first"])
  async def test_validates_under_locks(self, scratch_engine: AsyncEngine, ordering: str) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      owner, voucher = await seed_owner(seed)
      base = await set_up(seed, owner, voucher)
      await seed.commit()
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      snapshot = await base.on(client).route()
      await client.commit()
      pid = await backend_pid(other)
      if ordering == "route-first":
        await base.on(client).change_ledger()
        pending = asyncio.create_task(base.on(other).insert(snapshot))
      else:
        await base.on(client).insert(snapshot)
        pending = asyncio.create_task(base.on(other).change_ledger())
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      if ordering == "route-first":
        assert (await pending_refusal(pending)).code == "PT409"
        await other.rollback()
      else:
        await pending
        await other.commit()
      found = await rows(client, "SELECT cash_account_id FROM transactions WHERE bank_connection_id = :b", b=base.connection_id)
      assert found == ([] if ordering == "route-first" else [{"cash_account_id": base.cash_id}])
