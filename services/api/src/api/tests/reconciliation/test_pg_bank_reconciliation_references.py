"""Port of tests/pg/bank-reconciliation-references.pg.test.ts: a sign-off or reconciliation underlag keyed
`bank:<cash account id>` is a text reference to a cash account. guard_bank_reconciliation_reference (kept SQL, on both
tables) validates it under the company's cash-account lock, and a twin retirement (promote_psd2_cash_account) keeps the
twin while such a reference exists.

The guard cases run now. Every case that promotes waits on banking's promote_psd2_cash_account (needs_stub, PLAN 4.10):
the retirement-dependency cases and both races. Accounted's asRole('authenticated') with the owner's JWT is as_user; the
viewer's 42501 came from RLS there and comes from the guard's lock_cash_account_company here (a viewer may not write
the company's cash accounts). The races run on a scratch database of this module's own, where transactions commit.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.service import promote_psd2_cash_account
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

needs_promote = pytest.mark.needs_stub("api.cash_accounts.service.promote_psd2_cash_account")

type Kind = Literal["sign-off", "attachment"]
KINDS: tuple[Kind, ...] = ("sign-off", "attachment")
IBAN = "SE0000000000000000000061"


@dataclass(frozen=True, slots=True)
class World:
  owner: Seeded
  connection_id: UUID
  keeper_id: UUID
  twin_id: UUID


async def set_up(session: AsyncSession, owner: Seeded | None = None) -> World:
  owner = owner or await seed_company(session)
  connection_id, keeper_id, twin_id = uuid4(), uuid4(), uuid4()
  await session.execute(
    text("""INSERT INTO bank_connections (id, company_id, user_id, session_id, status, accounts_data)
            VALUES (:id, :c, :u, 'reconciliation-reference-session', 'active', CAST(:accounts AS jsonb))"""),
    {
      "id": connection_id,
      "c": owner.company_id,
      "u": owner.user_id,
      "accounts": f'[{{"uid": "reconciliation-reference-uid", "iban": "{IBAN}", "currency": "SEK", "enabled": true, "ledger_account": "1931"}}]',
    },
  )
  await session.execute(
    text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, source) VALUES (:id, :c, '1930', 'SEK', :iban, 'manual')"),
    {"id": keeper_id, "c": owner.company_id, "iban": IBAN},
  )
  await session.execute(
    text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
            VALUES (:id, :c, '1931', 'SEK', :iban, :conn, 'reconciliation-reference-uid')"""),
    {"id": twin_id, "c": owner.company_id, "iban": IBAN, "conn": connection_id},
  )
  return World(owner, connection_id, keeper_id, twin_id)


async def reference(session: AsyncSession, w: World, kind: Kind, key: str | None = None) -> UUID:
  row_id = uuid4()
  key = key or f"bank:{w.twin_id}"
  if kind == "sign-off":
    await session.execute(
      text("INSERT INTO account_reconciliations (id, company_id, account_key, through_date, signed_by) VALUES (:id, :c, :key, '2026-06-01', :u)"),
      {"id": row_id, "c": w.owner.company_id, "key": key, "u": w.owner.user_id},
    )
  else:
    # The file where attach_underlag puts it: a member's row names no other key.
    await session.execute(
      text("""INSERT INTO account_reconciliation_attachments (id, company_id, account_key, through_date, uploaded_by, file_name, mime_type,
                size_bytes, storage_bucket, storage_path, sha256)
              VALUES (:id, :c, :key, '2026-06-01', :u, 'synthetic.txt', 'text/plain', 0, 'documents', :path, repeat('a', 64))"""),
      {
        "id": row_id,
        "c": w.owner.company_id,
        "key": key,
        "u": w.owner.user_id,
        "path": f"documents/{w.owner.company_id}/reconciliation/{row_id}_synthetic.txt",
      },
    )
  return row_id


async def promote(session: AsyncSession, w: World) -> Any:
  return await promote_psd2_cash_account(
    session,
    w.owner.company_id,
    {
      "bank_connection_id": str(w.connection_id),
      "external_uid": "reconciliation-reference-uid",
      "expected_session_id": "reconciliation-reference-session",
      "currency": "SEK",
      "ledger_account": "1930",
      "iban": IBAN,
      "reuse_cash_account_id": str(w.keeper_id),
    },
  )


def sqlstate(err: BaseException) -> str | None:
  """The SQLSTATE of a refusal: a DBAPIError's driver cause, or a ported RPC's own code."""
  orig = getattr(err, "orig", None)
  cause = orig.__cause__ if orig is not None else None
  return getattr(cause, "sqlstate", None) or getattr(err, "sqlstate", None) or getattr(err, "code", None)


async def promote_refused(session: AsyncSession, w: World, code: str, message: str | None = None) -> None:
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      await promote(session, w)
  assert sqlstate(raised.value) == code
  if message is not None:
    assert message in str(raised.value)


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  return await set_up(session)


class TestBankReconciliationTextReferences:
  @needs_promote
  @pytest.mark.parametrize("kind", KINDS)
  async def test_retains_a_valid_reference_as_a_retirement_dependency(self, session: AsyncSession, world: World, kind: Kind) -> None:
    async with as_user(session, world.owner.user_id, world.owner.company_id):
      await reference(session, world, kind)
      await promote_refused(session, world, "23514", "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES")

  @pytest.mark.parametrize("kind", KINDS)
  async def test_refuses_a_reference_for_an_absent_cash_row(self, session: AsyncSession, world: World, kind: Kind) -> None:
    async with refused(session, "CASH_ACCOUNT_REFERENCE_CHANGED") as refusal:
      await reference(session, world, kind, f"bank:{uuid4()}")
    assert refusal.sqlstate == "PT409"

  @pytest.mark.parametrize("kind", KINDS)
  async def test_refuses_a_reference_whose_cash_row_belongs_to_another_company(self, session: AsyncSession, world: World, kind: Kind) -> None:
    foreign = await seed_company(session)
    foreign_cash = uuid4()
    await session.execute(
      text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency) VALUES (:id, :c, '1930', 'SEK')"),
      {"id": foreign_cash, "c": foreign.company_id},
    )
    async with refused(session) as refusal:
      await reference(session, world, kind, f"bank:{foreign_cash}")
    assert refusal.sqlstate == "PT409"

  @pytest.mark.parametrize("kind", KINDS)
  async def test_accepts_existing_non_bank_keys(self, session: AsyncSession, world: World, kind: Kind) -> None:
    await reference(session, world, kind, "skattekonto")
    await reference(session, world, kind, "manual:2440")

  @pytest.mark.parametrize("kind", KINDS)
  async def test_denies_a_viewer_creating_a_reference(self, session: AsyncSession, world: World, kind: Kind) -> None:
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": world.owner.company_id})
    async with as_user(session, world.owner.user_id, world.owner.company_id):
      async with refused(session) as refusal:
        await reference(session, world, kind)
    assert refusal.sqlstate == "42501"

  async def test_validates_a_changed_signoff_key_before_moving_its_reference(self, session: AsyncSession, world: World) -> None:
    row_id = await reference(session, world, "sign-off")
    async with refused(session) as refusal:
      await session.execute(text("UPDATE account_reconciliations SET account_key = :key WHERE id = :id"), {"id": row_id, "key": f"bank:{uuid4()}"})
    assert refusal.sqlstate == "PT409"

  @needs_promote
  @pytest.mark.parametrize("kind", KINDS)
  async def test_allows_the_existing_reopen_or_removal_stamp_without_changing_its_reference(self, session: AsyncSession, world: World, kind: Kind) -> None:
    row_id = await reference(session, world, kind)
    if kind == "sign-off":
      await session.execute(
        text("UPDATE account_reconciliations SET reopened_at = now(), reopened_by = :u, reopen_reason = 'PG fixture' WHERE id = :id"),
        {"id": row_id, "u": world.owner.user_id},
      )
    else:
      await session.execute(
        text("UPDATE account_reconciliation_attachments SET removed_at = now(), removed_by = :u, removed_reason = 'PG fixture' WHERE id = :id"),
        {"id": row_id, "u": world.owner.user_id},
      )
    await promote_refused(session, world, "23514")


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_reconciliation_references") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_bank_reconciliation_references", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    w = await set_up(seed)
    await seed.commit()
  return w


async def wait_blocked(engine: AsyncEngine, pid: int) -> bool:
  async with AsyncSession(engine) as probe:
    for _ in range(100):
      blocked = (await probe.execute(text("SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": pid})).scalar_one()
      await probe.rollback()
      if blocked:
        return True
      await asyncio.sleep(0.02)
  return False


class TestReconciliationReferenceAndRetirementConcurrency:
  @needs_promote
  @pytest.mark.parametrize("kind", KINDS)
  async def test_rejects_a_new_reference_when_retirement_wins_first(self, scratch_engine: AsyncEngine, kind: Kind) -> None:
    w = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await promote(client, w)
      await other.execute(text("SET LOCAL statement_timeout = '3s'"))
      with pytest.raises(Exception) as raised:
        await reference(other, w, kind)
      assert sqlstate(raised.value) == "PT409"
      await other.rollback()
      await client.commit()
      with pytest.raises(Exception) as raised:
        await reference(other, w, kind)
      assert sqlstate(raised.value) == "PT409"
      assert "CASH_ACCOUNT_REFERENCE_CHANGED" in str(raised.value)
      await other.rollback()

  @needs_promote
  @pytest.mark.parametrize("kind", KINDS)
  async def test_retains_the_twin_when_a_reference_wins_first(self, scratch_engine: AsyncEngine, kind: Kind) -> None:
    w = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await reference(client, w, kind)
      await other.execute(text("SET LOCAL statement_timeout = '8s'"))
      pid = int((await other.execute(text("SELECT pg_backend_pid()"))).scalar_one())
      pending = asyncio.create_task(promote(other, w))
      assert await wait_blocked(scratch_engine, pid)
      await client.commit()
      with pytest.raises(Exception) as raised:
        await pending
      assert sqlstate(raised.value) == "23514"
      assert "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES" in str(raised.value)
      await other.rollback()
      twin = (await client.execute(text("SELECT id FROM cash_accounts WHERE id = :id"), {"id": w.twin_id})).scalars().all()
      assert twin == [w.twin_id]
