"""Port of tests/pg/cash-transaction-anchors.pg.test.ts (19 counted, 22 `it` blocks: the counter skipped the three
`it.each<Kind>(...)` forms, all ported): the bank-anchor guards kept in SQL (guard_cash_transaction_anchor on the
payment and junction tables, the transactions binding guard, validate_journal_bank_anchors at posting,
lock_cash_account_company), exercised against commit_journal_entry (api.bookkeeping.journal_rpc) and
promote_psd2_cash_account (api.cash_accounts.psd2), the python_service ports.

The TS ran on a superuser client; here the session has no user in its context (the trusted path) unless a case sets
one. "supports the %s write context": owner and member are `as_user`, service_role is `as_service`. The viewer's
company-lock refusal is the kept SQL function's own 42501. The races run on a scratch database of this module's own
with the seeds committed first, as the TS committed its beforeEach before racing.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.cash_accounts.psd2 import promote_psd2_cash_account
from api.tests.banking.pg_world import as_service, as_user, backend_pid, pending_refusal, refusal, rows, scalar, scratch_engine_for, wait_blocked
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000003"
UID = "pg-anchor-uid"
KINDS = ["direct", "junction", "customer-payment", "supplier-payment"]
ALL_KINDS = [*KINDS, "invoice", "supplier-invoice"]


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  keeper_id: str
  twin_id: str
  connection_id: str
  tx_id: str
  invoice_id: str
  supplier_invoice_id: str
  matching_entry: str = ""
  other_entry: str = ""

  def on(self, session: AsyncSession) -> "World":
    return replace(self, session=session)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def draft(self, ledger: str = "1931", context: list[dict[str, Any]] | None = None) -> str:
    entry_id = str(uuid4())
    await self.sql(
      """INSERT INTO journal_entries(id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description, source_type, status,
                                  bank_booking_context)
         VALUES (:id, :c, :u, :fp, 0, '2026-06-01', 'PG bank anchor', 'manual', 'draft', CAST(:ctx AS jsonb))""",
      id=entry_id,
      c=self.owner.company_id,
      u=self.owner.user_id,
      fp=self.owner.fiscal_period_id,
      ctx=json.dumps(context or []),
    )
    await self.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, :l, 0, 25), (:id, '2999', 25, 0)",
      id=entry_id,
      l=ledger,
    )
    return entry_id

  async def post(self, entry_id: str) -> None:
    await commit_journal_entry(self.session, self.owner.company_id, entry_id)

  async def anchor(self, kind: str, entry: str | None | object = ..., role: str = "bank_line") -> None:
    je = self.matching_entry if entry is ... else entry
    c, u, t = self.owner.company_id, self.owner.user_id, self.tx_id
    if kind == "direct":
      await self.sql("UPDATE transactions SET journal_entry_id = :je WHERE id = :t", t=t, je=je)
    elif kind == "invoice":
      await self.sql("UPDATE transactions SET invoice_id = :i WHERE id = :t", t=t, i=self.invoice_id)
    elif kind == "supplier-invoice":
      await self.sql("UPDATE transactions SET supplier_invoice_id = :i WHERE id = :t", t=t, i=self.supplier_invoice_id)
    elif kind == "junction":
      await self.sql(
        """INSERT INTO transaction_voucher_links(company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
           VALUES (:c, :u, :t, :je, -25, :r)""",
        c=c,
        u=u,
        t=t,
        je=je,
        r=role,
      )
    elif kind == "customer-payment":
      await self.sql(
        """INSERT INTO invoice_payments(company_id, user_id, transaction_id, journal_entry_id, invoice_id, payment_date, amount, currency)
           VALUES (:c, :u, :t, :je, :i, '2026-06-01', 12.5, 'SEK')""",
        c=c,
        u=u,
        t=t,
        je=je,
        i=self.invoice_id,
      )
    else:
      await self.sql(
        """INSERT INTO supplier_invoice_payments(company_id, user_id, transaction_id, journal_entry_id, supplier_invoice_id, payment_date, amount, currency)
           VALUES (:c, :u, :t, :je, :i, '2026-06-01', 12.5, 'SEK')""",
        c=c,
        u=u,
        t=t,
        je=je,
        i=self.supplier_invoice_id,
      )

  async def promote(self) -> dict[str, Any]:
    return await promote_psd2_cash_account(
      self.session,
      self.owner.company_id,
      {
        "bank_connection_id": self.connection_id,
        "external_uid": UID,
        "currency": "SEK",
        "ledger_account": "1930",
        "iban": IBAN,
        "reuse_cash_account_id": self.keeper_id,
        "expected_session_id": "pg-anchor-session",
      },
    )

  async def binding(self) -> str | None:
    value = await scalar(self.session, "SELECT cash_account_id FROM transactions WHERE id = :t", t=self.tx_id)
    return str(value) if value is not None else None

  async def rebind(self, cash_account_id: str) -> None:
    await self.sql("UPDATE transactions SET cash_account_id = :ca WHERE id = :t", t=self.tx_id, ca=cash_account_id)

  async def relink(self, stale: str) -> None:
    await self.sql(
      "UPDATE transactions SET cash_account_id = :ca, journal_entry_id = :je WHERE id = :t AND journal_entry_id = :stale",
      t=self.tx_id,
      ca=self.keeper_id,
      je=self.other_entry,
      stale=stale,
    )

  def context(self, cash_account_id: str | None, settlement: str) -> list[dict[str, Any]]:
    return [
      {
        "transaction_id": self.tx_id,
        "cash_account_id": cash_account_id,
        "settlement_account": settlement,
        "date": "2026-06-01",
        "amount": -25,
        "currency": "SEK",
      }
    ]


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  w = World(session, owner, str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()))
  await w.sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
       VALUES (:id, :c, :u, 'pg-anchor-session', 'active', CAST(:a AS jsonb))""",
    id=w.connection_id,
    c=owner.company_id,
    u=owner.user_id,
    a=json.dumps([{"uid": UID, "currency": "SEK", "iban": IBAN, "enabled": True, "ledger_account": "1931"}]),
  )
  await w.sql(
    "INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, source) VALUES (:id, :c, '1930', 'SEK', :iban, 'manual')",
    id=w.keeper_id,
    c=owner.company_id,
    iban=IBAN,
  )
  await w.sql(
    """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
       VALUES (:id, :c, '1931', 'SEK', :iban, :b, :uid)""",
    id=w.twin_id,
    c=owner.company_id,
    iban=IBAN,
    b=w.connection_id,
    uid=UID,
  )
  await w.sql(
    """INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description, cash_account_id)
       VALUES (:id, :c, :u, '2026-06-01', -25, 'SEK', 'PG anchor source', :ca)""",
    id=w.tx_id,
    c=owner.company_id,
    u=owner.user_id,
    ca=w.twin_id,
  )
  customer, supplier = str(uuid4()), str(uuid4())
  await w.sql(
    "INSERT INTO customers(id, company_id, user_id, name, customer_type) VALUES (:id, :c, :u, 'PG customer', 'swedish_business')",
    id=customer,
    c=owner.company_id,
    u=owner.user_id,
  )
  await w.sql(
    """INSERT INTO invoices(id, company_id, user_id, customer_id, invoice_date, due_date, status, currency, subtotal, vat_amount, total, paid_amount,
                            remaining_amount, vat_treatment)
       VALUES (:id, :c, :u, :cu, '2026-06-01', '2026-07-01', 'draft', 'SEK', 25, 0, 25, 0, 25, 'standard_25')""",
    id=w.invoice_id,
    c=owner.company_id,
    u=owner.user_id,
    cu=customer,
  )
  await w.sql(
    "INSERT INTO suppliers(id, company_id, user_id, name, supplier_type) VALUES (:id, :c, :u, 'PG supplier', 'swedish_business')",
    id=supplier,
    c=owner.company_id,
    u=owner.user_id,
  )
  await w.sql(
    """INSERT INTO supplier_invoices(id, company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
                                     status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment)
       VALUES (:id, :c, :u, :s, 1, 'PG-1', '2026-06-01', '2026-07-01', '2026-06-01', 'approved', 'SEK', 25, 0, 25, 0, 25, 'standard_25')""",
    id=w.supplier_invoice_id,
    c=owner.company_id,
    u=owner.user_id,
    s=supplier,
  )
  matching = await w.draft()
  await w.post(matching)
  other = await w.draft("1930")
  await w.post(other)
  return replace(w, matching_entry=matching, other_entry=other)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestBankTransactionAnchorValidation:
  @pytest.mark.parametrize("kind", KINDS)
  async def test_allows_a_matching_bank_side_including_partial_payments(self, w: World, kind: str) -> None:
    await w.anchor(kind)
    assert await w.binding() == w.twin_id
    assert (await w.promote())["moved"] == 0

  @pytest.mark.parametrize("kind", KINDS)
  async def test_refuses_a_link_on_another_bank_ledger(self, w: World, kind: str) -> None:
    refused = await refusal(w.session, w.anchor(kind, w.other_entry))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")

  @pytest.mark.parametrize("role", ["clearing", "other"])
  async def test_allows_the_junction_role_without_requiring_a_bank_line(self, w: World, role: str) -> None:
    await w.anchor("junction", w.other_entry, role)
    assert (await w.promote())["moved"] == 0

  @pytest.mark.parametrize("kind", ALL_KINDS)
  async def test_refuses_to_move_a_non_null_binding_protected_by(self, w: World, kind: str) -> None:
    await w.anchor(kind)
    refused = await refusal(w.session, w.rebind(w.keeper_id))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_BINDING_IN_USE")

  @pytest.mark.parametrize("kind", ["customer-payment", "supplier-payment"])
  async def test_retains_an_anchor_that_has_no_voucher_yet(self, w: World, kind: str) -> None:
    await w.anchor(kind, None)
    assert (await w.promote())["moved"] == 0

  async def test_allows_unanchored_movement_and_a_subsequent_link_to_its_new_ledger(self, w: World) -> None:
    await w.promote()
    await w.anchor("direct", w.other_entry)
    assert await w.binding() == w.keeper_id

  async def test_permits_unlinking_and_an_otherwise_unanchored_move(self, w: World) -> None:
    await w.anchor("direct")
    await w.anchor("direct", None)
    await w.rebind(w.keeper_id)
    assert await w.binding() == w.keeper_id

  @pytest.mark.parametrize("kind", ["matching", "different"])
  async def test_checks_the_posted_origin_before_null_to_cash_adoption(self, w: World, kind: str) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = null WHERE id = :t", t=w.tx_id)
    entry = await w.draft("1930", w.context(None, "1930"))
    await w.post(entry)
    if kind == "matching":
      await w.rebind(w.keeper_id)
      assert await w.binding() == w.keeper_id
    else:
      refused = await refusal(w.session, w.rebind(w.twin_id))
      assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")

  async def test_uses_the_origin_settlement_choice_even_when_its_voucher_contains_both_bank_ledgers(self, w: World) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = null WHERE id = :t", t=w.tx_id)
    entry = await w.draft("1930", w.context(None, "1930"))
    await w.sql(
      "INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, '1931', 0, 25), (:id, '2999', 25, 0)",
      id=entry,
    )
    await w.post(entry)
    assert (await refusal(w.session, w.rebind(w.twin_id))).code == "PT409"

  @pytest.mark.parametrize("kind", KINDS)
  async def test_revalidates_an_anchor_when_edited_draft_lines_are_posted(self, w: World, kind: str) -> None:
    entry = await w.draft()
    await w.anchor(kind, entry)
    await w.sql("UPDATE journal_entry_lines SET account_number = '1930' WHERE journal_entry_id = :id AND account_number = '1931'", id=entry)
    refused = await refusal(w.session, w.post(entry))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")
    assert await rows(w.session, "SELECT status, voucher_number FROM journal_entries WHERE id = :id", id=entry) == [{"status": "draft", "voucher_number": 0}]
    assert await scalar(w.session, "SELECT last_number FROM voucher_sequences WHERE company_id = :c", c=w.owner.company_id) == 2

  async def test_checks_a_changed_child_journal_reference_as_well_as_insert(self, w: World) -> None:
    await w.anchor("junction")
    refused = await refusal(
      w.session,
      w.session.execute(text("UPDATE transaction_voucher_links SET journal_entry_id = :je WHERE transaction_id = :t"), {"t": w.tx_id, "je": w.other_entry}),
    )
    assert refused.code == "PT409"

  @pytest.mark.parametrize("role", ["owner", "member", "service_role"])
  async def test_supports_the_write_context(self, w: World, role: str) -> None:
    if role == "member":
      await w.sql("UPDATE company_members SET role = 'member' WHERE company_id = :c", c=w.owner.company_id)
    if role == "service_role":
      await as_service(w.session)
    else:
      await as_user(w.session, w.owner.user_id)
    await w.anchor("direct")
    assert await w.binding() == w.twin_id

  async def test_rejects_a_cross_company_source_on_a_payment_row(self, w: World) -> None:
    foreign = await seed_company(w.session)
    foreign_tx = str(uuid4())
    await w.sql(
      """INSERT INTO transactions(id, company_id, user_id, date, amount, currency, description)
         VALUES (:id, :c, :u, '2026-06-01', -25, 'SEK', 'PG foreign source')""",
      id=foreign_tx,
      c=foreign.company_id,
      u=foreign.user_id,
    )
    refused = await refusal(
      w.session,
      w.session.execute(
        text("""INSERT INTO invoice_payments(company_id, user_id, invoice_id, transaction_id, payment_date, amount, currency)
                VALUES (:c, :u, :i, :t, '2026-06-01', 25, 'SEK')"""),
        {"c": w.owner.company_id, "u": w.owner.user_id, "i": w.invoice_id, "t": foreign_tx},
      ),
    )
    assert (refused.code, refused.message) == ("23503", "BANK_ANCHOR_TRANSACTION_NOT_FOUND")

  async def test_does_not_let_a_viewer_take_the_definer_company_lock(self, w: World) -> None:
    await w.sql("UPDATE company_members SET role = 'viewer' WHERE company_id = :c", c=w.owner.company_id)
    await as_user(w.session, w.owner.user_id)
    refused = await refusal(w.session, w.session.execute(text("SELECT lock_cash_account_company(:c, false)"), {"c": w.owner.company_id}))
    assert (refused.code, refused.message) == ("42501", "CASH_ACCOUNT_COMPANY_WRITE_DENIED")


async def stale_link(w: World, status: str) -> str:
  if status != "reversed":
    entry = await w.draft()
    await w.anchor("direct", entry)
    if status == "cancelled":
      await w.sql("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id", id=entry)
    return entry
  await w.anchor("direct")
  reversal = await w.draft()
  await w.sql("UPDATE journal_entries SET source_type = 'storno', reverses_id = :orig WHERE id = :id", id=reversal, orig=w.matching_entry)
  await w.sql("UPDATE journal_entry_lines SET debit_amount = credit_amount, credit_amount = debit_amount WHERE journal_entry_id = :id", id=reversal)
  await w.post(reversal)
  await w.sql("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :r WHERE id = :id", id=w.matching_entry, r=reversal)
  return w.matching_entry


class TestExplicitReconciliationAfterAStaleVoucherLink:
  @pytest.mark.parametrize("status", ["draft", "cancelled", "reversed"])
  async def test_allows_replacing_a_stale_pointer_with_a_posted_sibling_voucher(self, w: World, status: str) -> None:
    stale = await stale_link(w, status)
    await w.relink(stale)
    assert await w.binding() == w.keeper_id
    assert str(await scalar(w.session, "SELECT journal_entry_id FROM transactions WHERE id = :t", t=w.tx_id)) == w.other_entry

  async def test_keeps_automatic_promotion_from_moving_a_stale_direct_pointer(self, w: World) -> None:
    await stale_link(w, "reversed")
    assert (await w.promote())["moved"] == 0
    assert await w.binding() == w.twin_id

  @pytest.mark.parametrize("kind", ["junction", "customer-payment", "supplier-payment", "invoice", "supplier-invoice"])
  async def test_still_protects_a_separate_anchor_during_explicit_relinking(self, w: World, kind: str) -> None:
    stale = await stale_link(w, "reversed")
    await w.anchor(kind)
    refused = await refusal(w.session, w.relink(stale))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_BINDING_IN_USE")

  async def test_still_protects_a_posted_origin_during_explicit_relinking(self, w: World) -> None:
    stale = await stale_link(w, "reversed")
    entry = await w.draft("1931", w.context(w.twin_id, "1931"))
    await w.post(entry)
    refused = await refusal(w.session, w.relink(stale))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_BINDING_IN_USE")


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "cash_transaction_anchors") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_cash_transaction_anchors") as engine:
    yield engine


async def committed_world(engine: AsyncEngine) -> World:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    base = await set_up(seed)
    await seed.commit()
  return base


class TestBankAnchorAndRepairRaces:
  @pytest.mark.parametrize("kind", ALL_KINDS)
  async def test_retains_the_original_binding_when_the_anchor_wins(self, scratch_engine: AsyncEngine, kind: str) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      await base.on(client).anchor(kind)
      pending = asyncio.create_task(base.on(other).promote())
      try:
        await wait_blocked(scratch_engine, pid)
        await client.commit()
        assert (await pending)["moved"] == 0
        await other.commit()
        assert await base.on(client).binding() == base.twin_id
      finally:
        if not pending.done():
          pending.cancel()

  @pytest.mark.parametrize("kind", KINDS)
  async def test_refuses_a_stale_link_after_repair_wins(self, w: World, kind: str) -> None:
    await w.promote()
    refused = await refusal(w.session, w.anchor(kind))
    assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")

  @pytest.mark.parametrize("kind", KINDS)
  async def test_returns_a_conflict_instead_of_waiting_for_the_company_while_the_anchor_owns_its_source_lock(
    self, scratch_engine: AsyncEngine, kind: str
  ) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      await client.execute(text("SELECT lock_cash_account_company(:c)"), {"c": base.owner.company_id})
      await other.execute(text("SELECT id FROM transactions WHERE id = :t FOR UPDATE"), {"t": base.tx_id})
      await other.execute(text("SET LOCAL lock_timeout = '2s'"))
      refused = await pending_refusal(base.on(other).anchor(kind))
      assert (refused.code, refused.message) == ("PT409", "CASH_ACCOUNT_OPERATION_BUSY")
      await other.rollback()
      assert (await base.on(client).promote())["moved"] == 1
      await client.rollback()

  async def test_revalidates_the_direct_link_after_waiting_for_the_repaired_transaction_row(self, scratch_engine: AsyncEngine) -> None:
    base = await committed_world(scratch_engine)
    async with AsyncSession(scratch_engine, expire_on_commit=False) as client, AsyncSession(scratch_engine, expire_on_commit=False) as other:
      pid = await backend_pid(other)
      await base.on(client).promote()
      pending = asyncio.create_task(base.on(other).anchor("direct"))
      try:
        await wait_blocked(scratch_engine, pid)
        await client.commit()
        refused = await pending_refusal(pending)
        assert (refused.code, refused.message) == ("PT409", "BANK_ANCHOR_SETTLEMENT_CHANGED")
        await other.rollback()
        assert await base.on(client).binding() == base.keeper_id
      finally:
        if not pending.done():
          pending.cancel()
