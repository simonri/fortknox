"""Port of tests/pg/bank-booking-context.pg.test.ts (18): the kept guard_bank_booking_context trigger and
cash_transaction_is_movable helper, reached through commit_journal_entry (api.bookkeeping.journal_rpc, bookkeeping's
port) and promote_psd2_cash_account (api.cash_accounts.psd2).

Caller roles become session contexts (pg_world). Not here: the `anon` row of "denies %s company locking and posting"
(no anonymous database caller, PLAN 4.1 step 4; DECISIONS banking.tests.01). The four races run on a scratch database
of this module's own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.cash_accounts.psd2 import promote_psd2_cash_account
from api.tests.banking.pg_world import as_service, as_user, backend_pid, pending_refusal, refusal, scalar, scratch_engine_for, subset, wait_blocked
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000001"
UID = "pg-booking-uid"
DATE = "2026-06-01"


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: UUID
  keeper_id: UUID
  twin_id: UUID
  tx_id: UUID
  entry_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return World(session, self.owner, self.connection_id, self.keeper_id, self.twin_id, self.tx_id, self.entry_id)

  def context(self, **extra: Any) -> dict[str, Any]:
    return {
      "transaction_id": str(self.tx_id),
      "cash_account_id": str(self.twin_id),
      "settlement_account": "1931",
      "date": DATE,
      "amount": -25,
      "currency": "SEK",
      **{k: (str(v) if isinstance(v, UUID) else v) for k, v in extra.items()},
    }

  async def set_context(self, value: Any) -> None:
    await self.session.execute(
      text("UPDATE journal_entries SET bank_booking_context = CAST(:v AS jsonb) WHERE id = :id"), {"v": json.dumps(value), "id": self.entry_id}
    )

  async def commit(self) -> dict[str, int]:
    return await commit_journal_entry(self.session, self.owner.company_id, self.entry_id)

  async def promote(self) -> dict[str, Any]:
    return await promote_psd2_cash_account(
      self.session,
      self.owner.company_id,
      {
        "bank_connection_id": str(self.connection_id),
        "external_uid": UID,
        "currency": "SEK",
        "ledger_account": "1930",
        "iban": IBAN,
        "reuse_cash_account_id": str(self.keeper_id),
        "expected_session_id": "pg-booking-session",
      },
    )

  async def binding(self) -> UUID:
    return await scalar(self.session, "SELECT cash_account_id FROM transactions WHERE id = :id", id=self.tx_id)

  async def movable(self) -> bool:
    return await scalar(self.session, "SELECT public.cash_transaction_is_movable(:c, :t)", c=self.owner.company_id, t=self.tx_id)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def entry(self) -> tuple[str, int]:
    row = (await self.session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = :id"), {"id": self.entry_id})).one()
    return row[0], row[1]

  async def sequences(self) -> int:
    return await scalar(self.session, "SELECT count(*) FROM voucher_sequences WHERE company_id = :c", c=self.owner.company_id)


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  connection_id, keeper_id, twin_id, tx_id, entry_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
  w = World(session, owner, connection_id, keeper_id, twin_id, tx_id, entry_id)
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
       VALUES (:id, :c, :u, 'pg-booking-session', 'active', CAST(:a AS jsonb))""",
    id=connection_id,
    c=owner.company_id,
    u=owner.user_id,
    a=json.dumps([{"uid": UID, "currency": "SEK", "iban": IBAN, "ledger_account": "1931", "enabled": True}]),
  )
  await w.sql(
    "INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source) VALUES (:id, :c, '1930', 'SEK', :iban, 'manual')",
    id=keeper_id,
    c=owner.company_id,
    iban=IBAN,
  )
  await w.sql(
    """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
       VALUES (:id, :c, '1931', 'SEK', :iban, :b, :u)""",
    id=twin_id,
    c=owner.company_id,
    iban=IBAN,
    b=connection_id,
    u=UID,
  )
  await w.sql(
    """INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id)
       VALUES (:id, :c, :u, CAST(CAST(:d AS text) AS date), -25, 'SEK', 'PG booking origin', :cash)""",
    id=tx_id,
    c=owner.company_id,
    u=owner.user_id,
    d=DATE,
    cash=twin_id,
  )
  await w.sql(
    """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description, source_type, source_id,
         status, bank_booking_context)
       VALUES (:id, :c, :u, :p, 0, CAST(CAST(:d AS text) AS date), 'PG guarded booking', 'bank_transaction', :tx, 'draft', CAST(:ctx AS jsonb))""",
    id=entry_id,
    c=owner.company_id,
    u=owner.user_id,
    p=owner.fiscal_period_id,
    d=DATE,
    tx=tx_id,
    ctx=json.dumps([w.context()]),
  )
  await w.sql(
    "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1931', 0, 25), (:id, '2999', 25, 0)",
    id=entry_id,
  )
  return w


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestBankSourceValidationBeforeVoucherPosting:
  @pytest.mark.parametrize(
    "source_type", ["bank_transaction", "invoice_paid", "supplier_invoice_paid", "invoice_cash_payment", "supplier_invoice_cash_payment", "inbox_item"]
  )
  async def test_protects_the_posted_origin_before_its_later_anchor_request(self, w: World, source_type: str) -> None:
    await w.sql("UPDATE journal_entries SET source_type = :s WHERE id = :id", s=source_type, id=w.entry_id)
    assert await w.movable() is True
    assert (await w.commit())["voucher_number"] == 1
    assert await w.movable() is False
    assert subset(await w.promote(), {"moved": 0, "retired": [{"id": str(w.twin_id), "outcome": "demoted-to-manual"}]})
    assert await w.binding() == w.twin_id
    assert await scalar(w.session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=w.tx_id) is None

  @pytest.mark.parametrize(
    "change",
    [{"cash_account_id": None}, {"date": "2026-06-02"}, {"amount": -26}, {"currency": "EUR"}, {"transaction_id": "new"}],
    ids=["cash_account_id", "date", "amount", "currency", "transaction_id"],
  )
  async def test_rejects_changed_source_values_before_numbering(self, w: World, change: dict[str, Any]) -> None:
    if change.get("transaction_id") == "new":
      change = {"transaction_id": str(uuid4())}
    await w.set_context([w.context(**change)])
    if "transaction_id" in change:
      await w.sql("UPDATE journal_entries SET source_type = 'invoice_paid' WHERE id = :id", id=w.entry_id)
    refused = await refusal(w.session, w.commit())
    assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SOURCE_CHANGED")
    assert await w.entry() == ("draft", 0)
    assert await w.sequences() == 0

  @pytest.mark.parametrize("kind", ["empty", "other-source"])
  async def test_requires_a_bank_source_context_naming_source_id(self, w: World, kind: str) -> None:
    await w.set_context([] if kind == "empty" else [w.context(transaction_id=uuid4())])
    refused = await refusal(w.session, w.commit())
    assert (refused.code, refused.message) == ("23514", "BANK_BOOKING_CONTEXT_REQUIRED")

  @pytest.mark.parametrize("kind", ["missing-key", "null-value", "duplicate"])
  async def test_rejects_malformed_context(self, w: World, kind: str) -> None:
    value = w.context()
    if kind == "missing-key":
      del value["cash_account_id"]
    if kind == "null-value":
      value["amount"] = None
    await w.set_context([value, value] if kind == "duplicate" else [value])
    refused = await refusal(w.session, w.commit())
    assert (refused.code, refused.message) == ("23514", "BANK_BOOKING_CONTEXT_INVALID")

  async def test_rejects_a_different_settlement_ledger_even_if_a_transfer_contains_both_ledgers(self, w: World) -> None:
    await w.set_context([w.context(settlement_account="1930")])
    await w.sql("UPDATE journal_entry_lines SET account_number = '1930' WHERE journal_entry_id = :id AND account_number = '2999'", id=w.entry_id)
    refused = await refusal(w.session, w.commit())
    assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SETTLEMENT_CHANGED")

  async def test_rejects_draft_edits_that_remove_the_expected_bank_side(self, w: World) -> None:
    await w.sql("UPDATE journal_entry_lines SET debit_amount = credit_amount, credit_amount = debit_amount WHERE journal_entry_id = :id", id=w.entry_id)
    refused = await refusal(w.session, w.commit())
    assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SETTLEMENT_CHANGED")

  async def test_allows_partial_payments_without_demanding_that_a_voucher_consumes_the_entire_source_row(self, w: World) -> None:
    await w.sql("UPDATE journal_entry_lines SET debit_amount = debit_amount / 2, credit_amount = credit_amount / 2 WHERE journal_entry_id = :id", id=w.entry_id)
    assert (await w.commit())["voucher_number"] == 1

  async def test_allows_incoming_and_outgoing_source_rows_in_one_balanced_voucher(self, w: World) -> None:
    other_tx = uuid4()
    await w.sql(
      """INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id)
         VALUES (:id, :c, :u, CAST(CAST(:d AS text) AS date), 10, 'SEK', 'PG incoming origin', :cash)""",
      id=other_tx,
      c=w.owner.company_id,
      u=w.owner.user_id,
      d=DATE,
      cash=w.twin_id,
    )
    await w.set_context([w.context(), w.context(transaction_id=other_tx, amount=10)])
    await w.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1931', 10, 0), (:id, '2999', 0, 10)",
      id=w.entry_id,
    )
    assert (await w.commit())["voucher_number"] == 1

  @pytest.mark.parametrize("kind", ["sole", "ambiguous"])
  async def test_matches_the_enabled_account_fallback_for_an_unbound_source(self, w: World, kind: str) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = null WHERE id = :id", id=w.tx_id)
    if kind == "sole":
      await w.sql("DELETE FROM cash_accounts WHERE id = :id", id=w.keeper_id)
    else:
      await w.sql("UPDATE journal_entry_lines SET account_number = '1930' WHERE journal_entry_id = :id AND account_number = '1931'", id=w.entry_id)
    await w.set_context([w.context(cash_account_id=None, settlement_account="1931" if kind == "sole" else "1930")])
    assert (await w.commit())["voucher_number"] == 1

  async def test_commits_an_explicit_permitted_sibling_move_with_the_voucher(self, w: World) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = :k WHERE id = :id", k=w.keeper_id, id=w.tx_id)
    await w.set_context([w.context(cash_account_id=w.keeper_id, target_cash_account_id=w.twin_id)])
    assert (await w.commit())["voucher_number"] == 1
    assert await w.binding() == w.twin_id
    assert await w.movable() is False

  async def test_rolls_back_an_intended_sibling_move_when_the_final_bank_line_check_fails(self, w: World) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = :k WHERE id = :id", k=w.keeper_id, id=w.tx_id)
    await w.set_context([w.context(cash_account_id=w.keeper_id, target_cash_account_id=w.twin_id, settlement_account="1930")])
    assert (await refusal(w.session, w.commit())).code == "PT409"
    assert await w.binding() == w.keeper_id

  @pytest.mark.parametrize("kind", ["different-physical-account", "disabled", "held-source"])
  async def test_refuses_an_invalid_sibling_move(self, w: World, kind: str) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = :k WHERE id = :id", k=w.keeper_id, id=w.tx_id)
    await w.set_context([w.context(cash_account_id=w.keeper_id, target_cash_account_id=w.twin_id)])
    if kind == "different-physical-account":
      await w.sql("UPDATE cash_accounts SET iban = 'OTHER' WHERE id = :id", id=w.twin_id)
    if kind == "disabled":
      await w.sql("UPDATE cash_accounts SET enabled = false WHERE id = :id", id=w.twin_id)
    if kind == "held-source":
      await w.sql("UPDATE bank_connections SET status = 'error' WHERE id = :id", id=w.connection_id)
      await w.sql("UPDATE cash_accounts SET bank_connection_id = :b WHERE id = :id", b=w.connection_id, id=w.keeper_id)
    refused = await refusal(w.session, w.commit())
    assert (refused.code, refused.message) == ("23514", "BANK_BOOKING_REBIND_REFUSED")

  async def test_retains_existing_posted_entry_immutability_for_the_new_context(self, w: World) -> None:
    await w.commit()
    await refusal(w.session, w.set_context([]))

  async def test_still_posts_manual_entries_without_a_bank_origin(self, w: World) -> None:
    await w.sql(
      "UPDATE journal_entries SET source_type = 'manual', source_id = null, bank_booking_context = '[]' WHERE id = :id",
      id=w.entry_id,
    )
    assert (await w.commit())["voucher_number"] == 1

  @pytest.mark.parametrize("role", ["member", "owner", "service_role"])
  async def test_supports_authorized_posting_and_company_locking(self, w: World, role: str) -> None:
    if role == "member":
      await w.sql("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u", c=w.owner.company_id, u=w.owner.user_id)
    if role == "service_role":
      await as_service(w.session)
    else:
      await as_user(w.session, w.owner.user_id, w.owner.company_id)
    assert (await w.commit())["voucher_number"] == 1

  async def test_refuses_a_viewer_posting_a_manual_draft_before_consuming_a_voucher_number(self, w: World) -> None:
    await w.sql(
      "UPDATE journal_entries SET source_type = 'manual', source_id = null, bank_booking_context = '[]' WHERE id = :id",
      id=w.entry_id,
    )
    await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u", c=w.owner.company_id, u=w.owner.user_id)
    await as_user(w.session, w.owner.user_id, w.owner.company_id)
    assert (await refusal(w.session, w.commit())).code == "42501"
    await as_service(w.session)
    assert await w.entry() == ("draft", 0)
    assert await w.sequences() == 0

  @pytest.mark.parametrize("role", ["viewer", "other-company"])
  async def test_denies_company_locking_and_posting(self, w: World, role: str) -> None:
    if role == "viewer":
      await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u", c=w.owner.company_id, u=w.owner.user_id)
    await as_user(w.session, w.owner.user_id if role == "viewer" else uuid4())
    lock = w.session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": w.owner.company_id})
    assert (await refusal(w.session, lock)).code == "42501"
    assert (await refusal(w.session, w.commit())).code == "42501"


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "bank_booking_context") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_bank_booking_context") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


class TestBookingAndAccountPromotionConcurrency:
  @pytest.mark.parametrize("ordering", ["promotion-first", "booking-first"])
  async def test_serializes_the_ordering_before_posting_or_rebinding(self, scratch_engine: AsyncEngine, ordering: str) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      if ordering == "promotion-first":
        await base.on(client).promote()
        pending = asyncio.create_task(base.on(other).commit())
      else:
        await base.on(client).commit()
        pending = asyncio.create_task(base.on(other).promote())
      await wait_blocked(scratch_engine, pid)
      await client.commit()
      if ordering == "promotion-first":
        refused = await pending_refusal(pending)
        assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SOURCE_CHANGED")
        await other.rollback()
        assert await base.on(client).binding() == base.keeper_id
        assert await base.on(client).entry() == ("draft", 0)
      else:
        assert subset(await pending, {"moved": 0})
        await other.commit()
        assert await base.on(client).binding() == base.twin_id
        assert await base.on(client).movable() is False

  @pytest.mark.parametrize("ordering", ["edit-first", "commit-first"])
  async def test_rechecks_bank_lines_and_immutability(self, scratch_engine: AsyncEngine, ordering: str) -> None:
    base = await committed_world(scratch_engine)
    edit = "UPDATE journal_entry_lines SET account_number = '1930' WHERE journal_entry_id = :id AND account_number = '1931'"
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      if ordering == "edit-first":
        await base.on(client).sql(edit, id=base.entry_id)
        pending = asyncio.create_task(base.on(other).commit())
        await wait_blocked(scratch_engine, pid)
        await client.commit()
        refused = await pending_refusal(pending)
        assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SETTLEMENT_CHANGED")
        await other.rollback()
        return
      await base.on(client).commit()
      # A line writer already owns its line row when the trigger runs. Refuse an inverted company/journal wait while
      # posting is in flight.
      refused = await pending_refusal(base.on(other).sql(edit, id=base.entry_id))
      assert (refused.code, refused.message) == ("PT409", "CASH_ACCOUNT_OPERATION_BUSY")
      await other.rollback()
      await client.commit()
      refused = await pending_refusal(base.on(other).sql(edit, id=base.entry_id))
      assert "Cannot UPDATE lines of a posted journal entry" in refused.message
      await other.rollback()
