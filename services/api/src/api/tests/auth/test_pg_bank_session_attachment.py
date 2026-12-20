"""Port of tests/pg/bank-session-attachment.pg.test.ts (manifest: documents.tests.01), against api.auth.bank_session_attach
attach_shared_bank_session, the port of the RPC (test_pg_bank_session_attach.py pins its branches as well).

`attach(target, actor, source)` was the RPC as the service role; here it is the function called with no user in the
session context, the trusted server path. Its `RAISE ... USING ERRCODE` refusals are BankSessionAttachError with the
same SQLSTATE; the kept SQL guards still raise from the database.

Not here: "keeps the mutation service-only for anon/authenticated" (EXECUTE was revoked from both roles; no roles or
grants under PLAN 4.1 step 4).

The four races need transactions that really commit on two connections, so they run on a scratch database of this
module's own (api.tests.fixtures.scratch).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.bank_session_attach import AttachReceipt, BankSessionAttachError, attach_shared_bank_session
from api.cash_accounts.configuration import bank_configuration_token, save_bank_account_selection_rpc
from api.common.db.postgres import create_async_engine
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000091"
ACCOUNT: dict[str, Any] = {
  "uid": "free",
  "currency": "SEK",
  "iban": IBAN,
  "enabled": False,
  "ledger_account": "1935",
  "dedup_scope": "source-scope",
  "claimed_by_company_id": "old-claim",
  "claimed_by_company_name": "Old",
  "deselected_elsewhere": True,
}


@dataclass(frozen=True, slots=True)
class Fixture:
  owner: Seeded
  source_id: UUID
  target_id: UUID
  third_id: UUID
  session_id: str


async def set_up(session: AsyncSession) -> Fixture:
  owner = await seed_company(session)
  target_id, third_id, source_id, session_id = uuid4(), uuid4(), uuid4(), str(uuid4())
  await session.execute(
    text("""
      INSERT INTO companies (id, name, entity_type, created_by) VALUES
        (:t, 'PG attachment target', 'aktiebolag', :u), (:th, 'PG attachment third', 'aktiebolag', :u)
    """),
    {"t": target_id, "th": third_id, "u": owner.user_id},
  )
  await session.execute(
    text("INSERT INTO company_members (company_id, user_id, role) VALUES (:t, :u, 'owner'), (:th, :u, 'owner')"),
    {"t": target_id, "th": third_id, "u": owner.user_id},
  )
  await session.execute(
    text("""
      INSERT INTO bank_connections (id, company_id, user_id, provider, bank_name, status, session_id, consent_expires, psu_type, accounts_data)
      VALUES (:id, :c, :u, 'seb-se', 'Attachment bank', 'active', :s, clock_timestamp() + interval '1 year', 'business', CAST(:a AS jsonb))
    """),
    {"id": source_id, "c": owner.company_id, "u": owner.user_id, "s": session_id, "a": json.dumps([ACCOUNT])},
  )
  return Fixture(owner, source_id, target_id, third_id, session_id)


@pytest_asyncio.fixture
async def f(session: AsyncSession) -> Fixture:
  return await set_up(session)


async def attach(session: AsyncSession, f: Fixture, *, target: UUID | None = None, actor: UUID | None = None, source: UUID | None = None) -> AttachReceipt:
  return await attach_shared_bank_session(session, target or f.target_id, actor or f.owner.user_id, source or f.source_id)


async def source_accounts(session: AsyncSession, f: Fixture, accounts: list[Any]) -> None:
  await session.execute(text("UPDATE bank_connections SET accounts_data = CAST(:a AS jsonb) WHERE id = :id"), {"id": f.source_id, "a": json.dumps(accounts)})


async def claim_cash(session: AsyncSession, company_id: UUID, enabled: bool = True, iban: str = IBAN) -> None:
  await session.execute(
    text("INSERT INTO cash_accounts (company_id, ledger_account, currency, iban, enabled) VALUES (:c, '1930', 'SEK', :i, :e)"),
    {"c": company_id, "i": iban, "e": enabled},
  )


async def carrier(session: AsyncSession, f: Fixture, status: str = "pending_selection", enabled: bool = True) -> None:
  await session.execute(
    text("""
      INSERT INTO bank_connections (company_id, user_id, provider, bank_name, status, session_id, consent_expires, accounts_data)
      VALUES (:c, :u, 'lunar-se', 'Other bank', :status, :s, clock_timestamp() + interval '1 year', CAST(:a AS jsonb))
    """),
    {"c": f.third_id, "u": f.owner.user_id, "status": status, "s": str(uuid4()), "a": json.dumps([{**ACCOUNT, "enabled": enabled}])},
  )


async def rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c ORDER BY id"), {"c": company_id})).mappings()]


async def refused_with(statement: Any, sqlstate: str, message: str | None = None) -> None:
  with pytest.raises(BankSessionAttachError) as raised:
    await statement
  assert raised.value.sqlstate == sqlstate
  if message is not None:
    assert str(raised.value) == message


class TestCheckedSharedSessionInsertion:
  async def test_uses_current_consent_and_unclaimed_metadata_while_leaving_mirrors_to_the_picker(self, session: AsyncSession, f: Fixture) -> None:
    receipt = await attach(session, f)
    assert set(receipt) == {"connection_id", "account_count", "bank_name", "consent_expires"}
    assert receipt["account_count"] == 1
    assert receipt["bank_name"] == "Attachment bank"
    assert isinstance(receipt["connection_id"], str)
    assert isinstance(receipt["consent_expires"], datetime)
    [row] = await rows(session, f.target_id)
    assert {k: row[k] for k in ("company_id", "user_id", "session_id", "provider", "psu_type", "status")} == {
      "company_id": f.target_id,
      "user_id": f.owner.user_id,
      "session_id": f.session_id,
      "provider": "seb-se",
      "psu_type": "business",
      "status": "pending_selection",
    }
    assert str(row["id"]) == receipt["connection_id"]
    assert row["accounts_data"] == [{"uid": "free", "currency": "SEK", "iban": IBAN, "enabled": True, "dedup_scope": "source-scope"}]
    assert await session.scalar(text("SELECT count(*) FROM cash_accounts WHERE company_id = :c"), {"c": f.target_id}) == 0
    assert (await rows(session, f.owner.company_id))[0]["accounts_data"] == [ACCOUNT]

  async def test_deduplicates_normalized_ibans_and_excludes_accounts_without_ibans(self, session: AsyncSession, f: Fixture) -> None:
    await source_accounts(
      session,
      f,
      [ACCOUNT, {**ACCOUNT, "uid": "duplicate", "iban": IBAN.lower().replace("se", "se ", 1)}, {**ACCOUNT, "uid": "no-iban", "iban": None}],
    )
    assert (await attach(session, f))["account_count"] == 1

  async def test_keeps_the_conservative_one_resource_per_iban_rule_across_currency_pockets(self, session: AsyncSession, f: Fixture) -> None:
    await source_accounts(session, f, [ACCOUNT, {**ACCOUNT, "uid": "eur", "currency": "EUR"}])
    assert (await attach(session, f))["account_count"] == 1

  # f55bc8614 drops "target": its own unbound cash account no longer claims (20261125120100; documents.delta.03 ports
  # the rest of the test file's delta).
  @pytest.mark.parametrize("where", ["source", "third"])
  async def test_refuses_an_iban_currently_claimed_by_enabled_cash(self, session: AsyncSession, f: Fixture, where: str) -> None:
    await claim_cash(session, {"source": f.owner.company_id, "third": f.third_id}[where])
    await refused_with(attach(session, f), "P0002")

  # One-session bank: the source's new login ended the target's own session, and the source's session now lists the
  # target's account. The target's own cash account is a claim only while a connection may still feed it.
  async def target_cash(self, session: AsyncSession, f: Fixture, status: str | None) -> UUID:
    connection_id: UUID | None = None
    if status:
      connection_id = uuid4()
      await session.execute(
        text("""
          INSERT INTO bank_connections (id, company_id, user_id, provider, bank_name, status, session_id, consent_expires, accounts_data)
          VALUES (:id, :c, :u, 'other-se', 'Target bank', :status, :s, clock_timestamp() + interval '1 year', CAST(:a AS jsonb))
        """),
        {
          "id": connection_id,
          "c": f.target_id,
          "u": f.owner.user_id,
          "status": status,
          "s": str(uuid4()),
          "a": json.dumps([{"uid": "old-uid", "currency": "SEK", "iban": IBAN, "enabled": True, "ledger_account": "1930"}]),
        },
      )
    return (
      await session.execute(
        text("""
          INSERT INTO cash_accounts (company_id, ledger_account, currency, iban, enabled, bank_connection_id, external_uid)
          VALUES (:c, '1930', 'SEK', :i, true, :b, :x) RETURNING id
        """),
        {"c": f.target_id, "i": IBAN, "b": connection_id, "x": "old-uid" if connection_id else None},
      )
    ).scalar_one()

  @pytest.mark.parametrize("status", ["expired", "revoked", None])
  async def test_offers_the_target_its_own_account_when_the_connection_holding_it_is_gone(self, session: AsyncSession, f: Fixture, status: str | None) -> None:
    await self.target_cash(session, f, status)
    receipt = await attach(session, f)
    assert receipt["account_count"] == 1
    attached = next(r for r in await rows(session, f.target_id) if str(r["id"]) == receipt["connection_id"])
    assert attached["accounts_data"] == [{"uid": "free", "currency": "SEK", "iban": IBAN, "enabled": True, "dedup_scope": "source-scope"}]

  @pytest.mark.parametrize("status", ["active", "pending_selection", "error", "pending"])
  async def test_refuses_the_target_its_own_account_while_a_connection_may_feed_it(self, session: AsyncSession, f: Fixture, status: str) -> None:
    await self.target_cash(session, f, status)
    await refused_with(attach(session, f), "P0002")

  async def test_refuses_a_third_company_the_targets_account_while_the_targets_row_is_enabled(self, session: AsyncSession, f: Fixture) -> None:
    await self.target_cash(session, f, "expired")
    await refused_with(attach(session, f, target=f.third_id), "P0002")

  async def test_lets_the_picker_save_move_the_existing_row_onto_the_shared_session(self, session: AsyncSession, f: Fixture) -> None:
    cash_id = await self.target_cash(session, f, "expired")
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
        VALUES (:c, :u, '1930', 'Företagskonto', 1, '19', 'asset', 'debit') ON CONFLICT (company_id, account_number) DO NOTHING
      """),
      {"c": f.target_id, "u": f.owner.user_id},
    )
    attached = (await attach(session, f))["connection_id"]
    token = await bank_configuration_token(session, f.target_id)
    await save_bank_account_selection_rpc(
      session,
      f.target_id,
      f.owner.user_id,
      attached,
      token,
      [{"uid": "free", "enabled": True, "currency": "SEK", "ledger_account": "1930", "reuse_cash_account_id": str(cash_id)}],
    )
    cash = [
      dict(r)
      for r in (
        await session.execute(text("SELECT id, bank_connection_id, external_uid, enabled FROM cash_accounts WHERE company_id = :c"), {"c": f.target_id})
      ).mappings()
    ]
    assert cash == [{"id": cash_id, "bank_connection_id": UUID(attached), "external_uid": "free", "enabled": True}]
    row = next(r for r in await rows(session, f.target_id) if str(r["id"]) == attached)
    assert (row["status"], row["session_id"]) == ("active", f.session_id)

  async def test_offers_only_remaining_unclaimed_accounts_not_the_stale_full_source_array(self, session: AsyncSession, f: Fixture) -> None:
    await source_accounts(session, f, [ACCOUNT, {**ACCOUNT, "uid": "available", "iban": "SE0092"}])
    await claim_cash(session, f.third_id)
    assert (await attach(session, f))["account_count"] == 1
    assert (await rows(session, f.target_id))[0]["accounts_data"][0]["uid"] == "available"

  async def test_offers_disabled_cash_accounts_and_disabled_carriers(self, session: AsyncSession, f: Fixture) -> None:
    await claim_cash(session, f.owner.company_id, enabled=False)
    await carrier(session, f, "active", enabled=False)
    assert (await attach(session, f))["account_count"] == 1

  @pytest.mark.parametrize("status", ["active", "pending_selection"])
  async def test_refuses_an_iban_carried_by_another_connection_before_any_cash_mirror_exists(self, session: AsyncSession, f: Fixture, status: str) -> None:
    await carrier(session, f, status)
    await refused_with(attach(session, f), "P0002")

  @pytest.mark.parametrize("status", ["expired", "error", "revoked"])
  async def test_preserves_the_existing_offer_rule_for_a_dead_carrier(self, session: AsyncSession, f: Fixture, status: str) -> None:
    await carrier(session, f, status)
    assert (await attach(session, f))["account_count"] == 1

  @pytest.mark.parametrize("status", ["active", "pending_selection"])
  async def test_refuses_a_second_target_connection_for_the_same_bank(self, session: AsyncSession, f: Fixture, status: str) -> None:
    await session.execute(
      text("INSERT INTO bank_connections (company_id, user_id, provider, status) VALUES (:c, :u, 'seb-se', :s)"),
      {"c": f.target_id, "u": f.owner.user_id, "s": status},
    )
    await refused_with(attach(session, f), "PT409", "BANK_ATTACH_ALREADY_CONNECTED")

  @pytest.mark.parametrize("invalid", ["expired", "error", "pending_selection", "revoked", "null-session", "expired-consent", "archived", "not-member"])
  async def test_refuses_an_invalid_source(self, session: AsyncSession, f: Fixture, invalid: str) -> None:
    if invalid == "null-session":
      await session.execute(text("UPDATE bank_connections SET session_id = NULL WHERE id = :id"), {"id": f.source_id})
    elif invalid == "expired-consent":
      await session.execute(text("UPDATE bank_connections SET consent_expires = clock_timestamp() - interval '1 second' WHERE id = :id"), {"id": f.source_id})
    elif invalid == "archived":
      await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :id"), {"id": f.owner.company_id})
    elif invalid == "not-member":
      await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": f.owner.company_id, "u": f.owner.user_id})
    else:
      await session.execute(text("UPDATE bank_connections SET status = :s WHERE id = :id"), {"id": f.source_id, "s": invalid})
    await refused_with(attach(session, f), "P0002")

  async def test_refuses_its_own_company_as_source(self, session: AsyncSession, f: Fixture) -> None:
    await refused_with(attach(session, f, target=f.owner.company_id), "P0002")

  async def test_does_not_reuse_another_users_consent_even_with_company_membership(self, session: AsyncSession, f: Fixture) -> None:
    other = await seed_company(session)
    await session.execute(text("UPDATE bank_connections SET user_id = :u WHERE id = :id"), {"id": f.source_id, "u": other.user_id})
    await refused_with(attach(session, f), "P0002")

  @pytest.mark.parametrize("invalid", ["viewer", "not-member", "archived"])
  async def test_denies_a_target_where_the_actor_cannot_write(self, session: AsyncSession, f: Fixture, invalid: str) -> None:
    if invalid == "viewer":
      await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": f.target_id})
    elif invalid == "not-member":
      await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": f.target_id})
    else:
      await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": f.target_id})
    await refused_with(attach(session, f), "42501")

  async def test_retains_source_read_access_for_an_actor_who_became_a_viewer_there(self, session: AsyncSession, f: Fixture) -> None:
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": f.owner.company_id})
    assert (await attach(session, f))["account_count"] == 1

  async def test_checks_cash_claims_beyond_a_postgrest_page(self, session: AsyncSession, f: Fixture) -> None:
    ibans = [f"SE{i:022d}" for i in range(1001)]
    await source_accounts(session, f, [{**ACCOUNT, "uid": f"uid-{i}", "iban": iban} for i, iban in enumerate(ibans)])
    await claim_cash(session, f.third_id, iban=ibans[1000])
    assert (await attach(session, f))["account_count"] == 1000

  async def test_refuses_malformed_offered_source_metadata_without_an_inserted_row(self, session: AsyncSession, f: Fixture) -> None:
    await source_accounts(session, f, [{**ACCOUNT, "currency": "invalid"}])
    await refused_with(attach(session, f), "PT409")
    assert await rows(session, f.target_id) == []


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_session_attachment") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_bank_session_attachment", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def committed_fixture(engine: AsyncEngine) -> Fixture:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    fixture = await set_up(seed)
    await seed.commit()
  return fixture


async def backend_pid(session: AsyncSession) -> int:
  return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def wait_blocked(engine: AsyncEngine, pid: int) -> None:
  async with AsyncSession(engine) as probe:
    for _ in range(100):
      blocked = (await probe.execute(text("SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": pid})).scalar_one()
      await probe.rollback()
      if blocked:
        return
      await asyncio.sleep(0.02)
  raise AssertionError("Expected writer to block on company lock")


class TestCrossCompanyAttachmentRaces:
  async def test_serializes_two_destination_attachments_so_only_the_first_reserves_an_iban(self, scratch_engine: AsyncEngine) -> None:
    f = await committed_fixture(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      receipt = await attach(client, f)
      await other.execute(text("SET LOCAL statement_timeout = '8s'"))
      pid = await backend_pid(other)
      pending = asyncio.create_task(attach(other, f, target=f.third_id))
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      await refused_with(pending, "P0002")
      await other.rollback()
      assert str((await rows(client, f.target_id))[0]["id"]) == receipt["connection_id"]
      assert await rows(client, f.third_id) == []

  async def test_rechecks_a_source_disconnected_while_attachment_waits(self, scratch_engine: AsyncEngine) -> None:
    f = await committed_fixture(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await client.execute(text("UPDATE bank_connections SET status = 'revoked', session_id = NULL WHERE id = :id"), {"id": f.source_id})
      await other.execute(text("SET LOCAL statement_timeout = '8s'"))
      pid = await backend_pid(other)
      pending = asyncio.create_task(attach(other, f))
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      await refused_with(pending, "P0002")
      await other.rollback()
      assert await rows(client, f.target_id) == []

  async def test_rejects_a_competing_cash_claim_while_attachment_holds_the_visible_companies(self, scratch_engine: AsyncEngine) -> None:
    f = await committed_fixture(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await attach(client, f)
      await other.execute(text("SET LOCAL statement_timeout = '3s'"))
      with pytest.raises(DBAPIError) as raised:
        await claim_cash(other, f.third_id)
      cause = raised.value.orig.__cause__ if raised.value.orig is not None else None
      assert getattr(cause, "sqlstate", None) == "PT409"
      await other.rollback()
      await client.rollback()

  async def test_rolls_back_a_late_provider_session_contention_without_inserting_a_pending_connection(self, scratch_engine: AsyncEngine) -> None:
    f = await committed_fixture(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await other.execute(text("SELECT lock_bank_provider_session('enablebanking', :s)"), {"s": f.session_id})
      with pytest.raises(DBAPIError) as raised:
        await attach(client, f)
      cause = raised.value.orig.__cause__ if raised.value.orig is not None else None
      assert getattr(cause, "sqlstate", None) == "PT409"
      await client.rollback()
      assert await rows(client, f.target_id) == []
      await other.rollback()
