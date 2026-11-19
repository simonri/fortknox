"""Port of tests/pg/cash-account-promotion.pg.test.ts (19): the promote_psd2_cash_account RPC
(api.cash_accounts.psd2) and the kept SQL helper cash_transaction_is_movable, against the kept configuration-writer
and cash-binding guards.

Caller roles become session contexts (pg_world): `authenticated` is a user in the context, `service_role` the
context without one. Not here, because Fortknox has no database roles or RLS (PLAN 4.1 step 4, DECISIONS
banking.tests.01): the `anon` and `missing-subject` (role authenticated without a sub) movability probes and the
anonymous half of "denies anonymous and unrelated-company callers"; "preserves a junction anchor hidden by caller
RLS" keeps its assertions without the restrictive RLS policy, which nothing would apply. The two races run on a
scratch database of this module's own.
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
from api.cash_accounts.psd2 import promote_psd2_cash_account
from api.tests.banking.pg_world import as_service, as_user, backend_pid, pending_refusal, refusal, rows, scalar, scratch_engine_for, subset, wait_blocked
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000001"
UID = "pg-promotion-live-uid"


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  voucher_id: UUID
  connection_id: UUID
  keeper_id: UUID
  twin_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.voucher_id, self.connection_id, self.keeper_id, self.twin_id)

  async def promote(self, extra: dict[str, Any] | None = None, retire: list[str] | None = None, company_id: UUID | None = None) -> dict[str, Any]:
    payload = {
      "bank_connection_id": str(self.connection_id),
      "external_uid": UID,
      "currency": "SEK",
      "ledger_account": "1930",
      "iban": IBAN,
      "reuse_cash_account_id": str(self.keeper_id),
      "expected_session_id": "pg-promotion-session",
      **(extra or {}),
    }
    return await promote_psd2_cash_account(self.session, company_id or self.owner.company_id, json.loads(json.dumps(payload)), retire or [])

  async def transaction(self, journal_entry_id: UUID | None = None) -> str:
    tx = uuid4()
    await self.session.execute(
      text("""INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id, journal_entry_id)
              VALUES (:id, :c, :u, '2026-01-02', -25, 'SEK', 'Promotion fixture', :cash, :je)"""),
      {"id": tx, "c": self.owner.company_id, "u": self.owner.user_id, "cash": self.twin_id, "je": journal_entry_id},
    )
    return str(tx)

  async def state(self) -> dict[str, Any]:
    cash = await rows(
      self.session,
      """SELECT id::text, ledger_account, bank_connection_id::text, external_uid, is_primary, name, bban
           FROM cash_accounts WHERE company_id = :c ORDER BY ledger_account""",
      c=self.owner.company_id,
    )
    tx = await rows(
      self.session,
      "SELECT id::text, cash_account_id::text, journal_entry_id::text FROM transactions WHERE company_id = :c ORDER BY id",
      c=self.owner.company_id,
    )
    connection = await scalar(self.session, "SELECT accounts_data FROM bank_connections WHERE id = :id", id=self.connection_id)
    return {"cash": cash, "tx": tx, "connection": {"accounts_data": connection}}

  async def movable(self, tx: str) -> bool:
    return await scalar(self.session, "SELECT public.cash_transaction_is_movable(:c, :t)", c=self.owner.company_id, t=tx)


async def seed_owner(session: AsyncSession) -> tuple[Seeded, UUID]:
  owner = await seed_company(session)
  voucher = await insert_posted_journal_entry(session, owner, voucher_number=0, entry_date=date(2026, 1, 2), lines=[Line("1931", 0, 25), Line("2999", 25, 0)])
  return owner, voucher


async def set_up(session: AsyncSession, owner: Seeded, voucher: UUID) -> World:
  connection_id, keeper_id, twin_id = uuid4(), uuid4(), uuid4()
  await session.execute(
    text("""INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
            VALUES (:id, :c, :u, 'pg-promotion-session', 'active', CAST(:a AS jsonb))"""),
    {
      "id": connection_id,
      "c": owner.company_id,
      "u": owner.user_id,
      "a": json.dumps([{"uid": UID, "currency": "SEK", "iban": IBAN, "ledger_account": "1931", "enabled": True}]),
    },
  )
  await session.execute(
    text("""INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source, name, bban)
            VALUES (:id, :c, '1930', 'SEK', :iban, 'manual', 'Existing keeper', 'typed bban')"""),
    {"id": keeper_id, "c": owner.company_id, "iban": IBAN},
  )
  await session.execute(
    text("""INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid, is_primary)
            VALUES (:id, :c, '1931', 'SEK', :iban, :b, :u, true)"""),
    {"id": twin_id, "c": owner.company_id, "iban": IBAN, "b": connection_id, "u": UID},
  )
  return World(session, owner, voucher, connection_id, keeper_id, twin_id)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner, voucher = await seed_owner(session)
  return await set_up(session, owner, voucher)


async def link(w: World, tx: str) -> None:
  await w.session.execute(
    text("""INSERT INTO transaction_voucher_links(company_id, user_id, transaction_id, journal_entry_id, allocated_amount)
            VALUES (:c, :u, :t, :je, -25)"""),
    {"c": w.owner.company_id, "u": w.owner.user_id, "t": tx, "je": w.voucher_id},
  )


class TestAtomicPsd2Promotion:
  async def test_creates_a_new_mirror_when_neither_the_identity_nor_its_ledger_has_a_holder(self, w: World) -> None:
    await w.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": w.owner.company_id})
    result = await w.promote({"reuse_cash_account_id": None, "bban": "bank bban", "name": "New mirror"})
    assert subset(result, {"moved": 0, "retired": []})
    cash = (await w.state())["cash"]
    assert len(cash) == 1
    assert subset(
      cash[0],
      {
        "id": str(result["cashAccountId"]),
        "ledger_account": "1930",
        "bank_connection_id": str(w.connection_id),
        "external_uid": UID,
        "bban": "bank bban",
        "name": "New mirror",
      },
    )

  async def test_rekeys_an_explicitly_paired_no_iban_account_from_the_same_connection_while_retaining_its_typed_bban(self, w: World) -> None:
    await w.session.execute(text("DELETE FROM cash_accounts WHERE id = :id"), {"id": w.twin_id})
    await w.session.execute(
      text("UPDATE cash_accounts SET iban = null, bank_connection_id = :b, external_uid = 'retired-uid' WHERE id = :id"),
      {"b": w.connection_id, "id": w.keeper_id},
    )
    await w.session.execute(text("UPDATE bank_connections SET accounts_data = accounts_data #- '{0,iban}' WHERE id = :id"), {"id": w.connection_id})
    assert subset(await w.promote({"iban": None}), {"cashAccountId": str(w.keeper_id), "moved": 0})
    assert subset((await w.state())["cash"][0], {"external_uid": UID, "bban": "typed bban"})

  async def test_moves_unanchored_rows_retires_the_twin_and_transfers_routing_and_primary_together(self, w: World) -> None:
    tx = await w.transaction()
    assert subset(await w.promote(), {"cashAccountId": str(w.keeper_id), "moved": 1, "retired": [{"id": str(w.twin_id), "outcome": "deleted", "moved": 1}]})
    assert subset(
      await w.state(),
      {
        "cash": [
          {
            "id": str(w.keeper_id),
            "ledger_account": "1930",
            "bank_connection_id": str(w.connection_id),
            "external_uid": UID,
            "is_primary": True,
            "name": "Existing keeper",
            "bban": "typed bban",
          }
        ],
        "tx": [{"id": tx, "cash_account_id": str(w.keeper_id), "journal_entry_id": None}],
        "connection": {"accounts_data": [{"uid": UID, "ledger_account": "1930"}]},
      },
    )

  async def test_retains_direct_and_junction_anchored_transactions_and_transfers_primary_from_the_retained_twin(self, w: World) -> None:
    direct = await w.transaction(w.voucher_id)
    junction = await w.transaction()
    movable = await w.transaction()
    await link(w, junction)
    assert subset(await w.promote(), {"moved": 1, "retired": [{"id": str(w.twin_id), "outcome": "demoted-to-manual"}]})
    after = await w.state()
    assert len(after["cash"]) == 2
    assert subset(after["cash"][1], {"id": str(w.twin_id), "bank_connection_id": None, "external_uid": None, "is_primary": False})
    for row in (
      {"id": direct, "cash_account_id": str(w.twin_id), "journal_entry_id": str(w.voucher_id)},
      {"id": junction, "cash_account_id": str(w.twin_id), "journal_entry_id": None},
      {"id": movable, "cash_account_id": str(w.keeper_id), "journal_entry_id": None},
    ):
      assert row in after["tx"]

  @pytest.mark.parametrize("anchor", ["invoice_id", "supplier_invoice_id", "invoice_payments", "supplier_invoice_payments"])
  async def test_keeps_a_transaction_anchored_through_it_on_the_retained_twin(self, w: World, anchor: str) -> None:
    supplier = anchor.startswith("supplier")
    parent_id, counterparty_id = uuid4(), uuid4()
    params = {"p": parent_id, "cp": counterparty_id, "c": w.owner.company_id, "u": w.owner.user_id}
    if supplier:
      await w.session.execute(
        text("INSERT INTO suppliers(id, company_id, user_id, name, supplier_type) VALUES (:cp, :c, :u, 'PG supplier', 'swedish_business')"), params
      )
      await w.session.execute(
        text("""INSERT INTO supplier_invoices(id, company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                  received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment)
                VALUES (:p, :c, :u, :cp, 1, 'PG-1', '2026-01-02', '2026-02-02', '2026-01-02', 'approved', 'SEK', 100, 0, 100, 0, 100, 'standard_25')"""),
        params,
      )
    else:
      await w.session.execute(
        text("INSERT INTO customers(id, company_id, user_id, name, customer_type) VALUES (:cp, :c, :u, 'PG customer', 'swedish_business')"), params
      )
      await w.session.execute(
        text("""INSERT INTO invoices(id, company_id, user_id, customer_id, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
                  paid_amount, remaining_amount, vat_treatment, vat_rate)
                VALUES (:p, :c, :u, :cp, '2026-01-02', '2026-02-02', 'draft', 'SEK', 100, 0, 100, 0, 100, 'standard_25', 25)"""),
        params,
      )
    tx = await w.transaction()
    if anchor in ("invoice_id", "supplier_invoice_id"):
      await w.session.execute(text(f"UPDATE transactions SET {anchor} = :p WHERE id = :t"), {"p": parent_id, "t": tx})
    else:
      parent_column = "supplier_invoice_id" if supplier else "invoice_id"
      await w.session.execute(
        text(f"""INSERT INTO {anchor}(company_id, user_id, {parent_column}, transaction_id, payment_date, amount, currency)
                 VALUES (:c, :u, :p, :t, '2026-01-02', 25, 'SEK')"""),
        {**params, "t": tx},
      )
    assert subset(await w.promote(), {"moved": 0, "retired": [{"id": str(w.twin_id), "outcome": "demoted-to-manual"}]})
    assert {"id": tx, "cash_account_id": str(w.twin_id), "journal_entry_id": None} in (await w.state())["tx"]

  async def test_moves_every_eligible_transaction_when_the_group_exceeds_the_rest_row_limit(self, w: World) -> None:
    await w.session.execute(
      text("""INSERT INTO transactions(company_id, user_id, date, amount, currency, description, cash_account_id)
              SELECT :c, :u, '2026-01-02', -25, 'SEK', 'PG bulk promotion', :cash FROM generate_series(1, 1101)"""),
      {"c": w.owner.company_id, "u": w.owner.user_id, "cash": w.twin_id},
    )
    assert subset(await w.promote(), {"moved": 1101})
    moved = "SELECT count(*) FROM transactions WHERE company_id = :c AND cash_account_id = :k"
    assert await scalar(w.session, moved, c=w.owner.company_id, k=w.keeper_id) == 1101

  async def test_rolls_back_deletion_rebinding_and_routing_when_a_late_keeper_update_fails_and_retry_succeeds(self, w: World) -> None:
    await w.transaction()
    before = await w.state()
    refused = await refusal(w.session, w.promote({"balance_updated_at": "2026-09-21T00:00:00Z", "balance": "invalid-number"}))
    assert refused.code == "22P02"
    assert await w.state() == before
    assert subset(await w.promote(), {"cashAccountId": str(w.keeper_id), "moved": 1})
    assert subset(await w.promote(), {"cashAccountId": str(w.keeper_id), "moved": 0, "retired": []})

  @pytest.mark.parametrize("dependency", ["invoice-configuration", "invoice-default", "reconciliation"])
  async def test_refuses_retirement_with_it_even_without_transactions(self, w: World, dependency: str) -> None:
    if dependency == "invoice-configuration":
      await w.session.execute(text("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id"), {"id": w.twin_id})
    if dependency == "invoice-default":
      await w.session.execute(
        text("INSERT INTO invoice_payee_defaults(company_id, currency, cash_account_id) VALUES (:c, 'SEK', :id)"), {"c": w.owner.company_id, "id": w.twin_id}
      )
    if dependency == "reconciliation":
      await w.session.execute(
        text("INSERT INTO account_reconciliations(company_id, account_key, through_date, signed_by) VALUES (:c, :k, '2026-01-02', :u)"),
        {"c": w.owner.company_id, "k": f"bank:{w.twin_id}", "u": w.owner.user_id},
      )
    before = await w.state()
    refused = await refusal(w.session, w.promote())
    assert (refused.code, refused.message) == ("23514", "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES")
    assert await w.state() == before

  async def test_retains_an_explicitly_included_manual_twin_and_preserves_the_keeper_invoice_configuration(self, w: World) -> None:
    manual_id = uuid4()
    await w.session.execute(
      text("INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source) VALUES (:id, :c, '1932', 'SEK', :iban, 'manual')"),
      {"id": manual_id, "c": w.owner.company_id, "iban": IBAN},
    )
    await w.session.execute(text("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id"), {"id": w.keeper_id})
    result = await w.promote({}, [str(manual_id)])
    assert any(subset(r, {"id": str(manual_id), "outcome": "kept-manual"}) for r in result["retired"])
    assert await scalar(w.session, "SELECT bankgiro FROM cash_accounts WHERE id = :id", id=w.keeper_id) == "123-4567"

  async def test_rejects_an_obsolete_session_before_writing(self, w: World) -> None:
    refused = await refusal(w.session, w.promote({"expected_session_id": "old-session"}))
    assert (refused.code, refused.message) == ("PT409", "CASH_ACCOUNT_SESSION_CHANGED")

  async def test_rejects_an_unrelated_physical_account_and_a_changed_keeper(self, w: World) -> None:
    assert (await refusal(w.session, w.promote({"reuse_cash_account_id": str(uuid4())}))).code == "PT409"
    await w.session.execute(text("UPDATE cash_accounts SET iban = 'OTHER' WHERE id = :id"), {"id": w.twin_id})
    refused = await refusal(w.session, w.promote())
    assert (refused.code, refused.message) == ("23514", "CASH_ACCOUNT_RETIREMENT_IDENTITY_CONFLICT")

  async def test_rejects_a_missing_explicitly_approved_retirement_instead_of_silently_doing_a_partial_promotion(self, w: World) -> None:
    await w.transaction()
    before = await w.state()
    refused = await refusal(w.session, w.promote({}, [str(uuid4())]))
    assert (refused.code, refused.message) == ("PT409", "CASH_ACCOUNT_RETIREMENT_CHANGED")
    assert await w.state() == before

  async def test_does_not_replace_a_newer_balance_with_a_delayed_callback_balance(self, w: World) -> None:
    await w.session.execute(text("UPDATE cash_accounts SET balance = 200, balance_updated_at = '2026-09-21T12:00:00Z' WHERE id = :id"), {"id": w.keeper_id})
    await w.promote({"balance": 100, "balance_updated_at": "2026-09-21T10:00:00Z"})
    assert await scalar(w.session, "SELECT balance::int FROM cash_accounts WHERE id = :id", id=w.keeper_id) == 200

  @pytest.mark.parametrize("role", ["authenticated", "service_role"])
  async def test_allows_a_checked_promotion(self, w: World, role: str) -> None:
    if role == "authenticated":
      await as_user(w.session, w.owner.user_id, w.owner.company_id)
    else:
      await as_service(w.session)
    assert subset(await w.promote(), {"cashAccountId": str(w.keeper_id)})

  async def test_preserves_a_junction_anchor_during_authenticated_promotion(self, w: World) -> None:
    # Accounted hid the anchor from the caller with a restrictive RLS policy; Fortknox has no RLS, and the anchor
    # check reads the junction table the same way for every caller.
    anchored = await w.transaction()
    movable = await w.transaction()
    await link(w, anchored)
    await as_user(w.session, w.owner.user_id, w.owner.company_id)
    assert await w.movable(anchored) is False
    assert await w.movable(movable) is True
    assert subset(await w.promote(), {"moved": 1, "retired": [{"id": str(w.twin_id), "outcome": "demoted-to-manual"}]})
    tx = (await w.state())["tx"]
    assert {"id": anchored, "cash_account_id": str(w.twin_id), "journal_entry_id": None} in tx
    assert {"id": movable, "cash_account_id": str(w.keeper_id), "journal_entry_id": None} in tx

  @pytest.mark.parametrize("caller", ["unrelated", "viewer"])
  async def test_denies_direct_movability_probes(self, w: World, caller: str) -> None:
    tx = await w.transaction()
    if caller == "viewer":
      await w.session.execute(
        text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": w.owner.company_id, "u": w.owner.user_id}
      )
      await as_user(w.session, w.owner.user_id)
    else:
      await as_user(w.session, await insert_user(w.session))
    refused = await refusal(w.session, w.movable(tx))
    assert refused.code == "42501"

  async def test_allows_the_service_role_to_inspect_anchors_without_jwt_claims(self, w: World) -> None:
    anchored = await w.transaction(w.voucher_id)
    movable = await w.transaction()
    await as_service(w.session)
    assert await w.movable(anchored) is False
    assert await w.movable(movable) is True

  async def test_denies_unrelated_company_callers(self, w: World) -> None:
    await as_user(w.session, await insert_user(w.session))
    assert (await refusal(w.session, w.promote())).code == "42501"


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "cash_account_promotion") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_cash_account_promotion") as engine:
    yield engine


class TestPromotionAndTransactionInsertionConcurrency:
  @pytest.mark.parametrize("ordering", ["promotion-first", "insert-first"])
  async def test_does_not_orphan_a_transaction(self, scratch_engine: AsyncEngine, ordering: str) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      owner, voucher = await seed_owner(seed)
      base = await set_up(seed, owner, voucher)
      await seed.commit()
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      if ordering == "promotion-first":
        await base.on(client).promote()
        pending = asyncio.create_task(base.on(other).transaction())
      else:
        await base.on(client).transaction()
        pending = asyncio.create_task(base.on(other).promote())
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      if ordering == "promotion-first":
        assert (await pending_refusal(pending)).code == "23503"
        await other.rollback()
      else:
        await pending
        await other.commit()
      found = await rows(client, "SELECT cash_account_id FROM transactions WHERE company_id = :c", c=owner.company_id)
      assert found == ([] if ordering == "promotion-first" else [{"cash_account_id": base.keeper_id}])
