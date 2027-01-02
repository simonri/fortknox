"""Port of tests/pg/atomic-bank-booking.pg.test.ts (41): the three writers that book a bank row in one step
(bulk_book_transactions, match_batch_allocate, create_expense_payout_batch) settle on the row's own ledger, keep a snapshot
of their source, and take the company's cash-history lock before any row, so none of them deadlocks with or outruns an
account promotion.

Caller roles become session contexts (pg_world). Not here: the `anon` row of "checks %s access to source capture" (no
anonymous database caller, PLAN 4.1 step 4). The races run on a scratch database of this module's own."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.assets.service import commit_asset_depreciation
from api.bookkeeping import journal_rpc
from api.bookkeeping.service import BookkeepingDatabaseError
from api.cash_accounts.primary import make_cash_account_primary
from api.cash_accounts.psd2 import promote_psd2_cash_account, set_cash_account_primary
from api.common.db import DBContext, set_session_context
from api.expenses.payout_batch_rpc import create_expense_payout_batch
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.reconciliation.match_batch_allocate import match_batch_allocate
from api.sie.opening_balance.replacement import commit_opening_balance_replacement
from api.supplier_invoices.voucher_settlement_rpc import attach_supplier_invoice_settlement_voucher, link_supplier_invoice_to_voucher
from api.tests.banking.pg_world import (
  as_user,
  backend_pid,
  insert_cash_account,
  insert_transaction,
  pending_refusal,
  refusal,
  rows,
  scalar,
  scratch_engine_for,
  subset,
  wait_blocked,
)
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.transactions.bank_booking_state import capture_bank_booking_context
from api.transactions.bulk_book import bulk_book_transactions_rpc
from api.transactions.stranded_relink import relink_stranded_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

Mode = Literal["bulk", "batch", "payout"]
MODES: tuple[Mode, ...] = ("bulk", "batch", "payout")
IBAN = "SE0000000000000000000002"
UID = "pg-atomic-booking"
DATE = "2026-06-01"
ACCOUNTS = (
  ("1930", 1, "asset", "debit"),
  ("1931", 1, "asset", "debit"),
  ("1932", 1, "asset", "debit"),
  ("2999", 2, "liability", "credit"),
  ("2893", 2, "liability", "credit"),
  ("2440", 2, "liability", "credit"),
  ("1510", 1, "asset", "debit"),
)


async def conflict(call: Awaitable[Any]) -> tuple[Any, Any]:
  """The SQLSTATE and message the call is refused with; the engine wraps what the database raised at the posting."""
  try:
    refused = await pending_refusal(call)
  except BookkeepingDatabaseError as error:
    return error.pgCode, error.cause
  return refused.code, refused.message


def bank_line(account: str, debit: int = 0, credit: int = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  connection_id: UUID
  keeper_id: UUID
  twin_id: UUID
  tx_id: UUID
  supplier_invoice_id: UUID
  customer_invoice_id: UUID
  claim_id: UUID

  def on(self, session: AsyncSession) -> "World":
    return replace(self, session=session)

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def bulk(self, tx_ids: list[UUID], *lines: dict[str, Any], existing: UUID | None = None) -> dict[str, Any]:
    entry = None if existing else {"description": "PG combined bank booking", "lines": list(lines)}
    return await bulk_book_transactions_rpc(self.session, tx_ids, existing, entry, self.owner.company_id, self.owner.user_id)

  async def batch(self, allocation: dict[str, Any]) -> dict[str, Any]:
    # The service role: only a backend caller may name the user it acts for.
    await set_session_context(self.session, DBContext(actor_type="system"))
    return await match_batch_allocate(self.session, self.tx_id, [allocation], self.owner.company_id, self.owner.user_id)

  async def book(self, mode: Mode, ledger: str = "1931") -> dict[str, Any]:
    if mode == "bulk":
      return await self.bulk([self.tx_id], bank_line(ledger, credit=25), bank_line("2999", debit=25))
    if mode == "batch":
      return await self.batch({"kind": "supplier_invoice", "supplier_invoice_id": str(self.supplier_invoice_id), "amount": 25})
    return await create_expense_payout_batch(
      self.session, self.owner.company_id, [str(self.claim_id)], DATE, ledger, None, self.owner.user_id, str(self.tx_id)
    )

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
        "expected_session_id": "pg-atomic-session",
      },
    )

  async def lock_company(self) -> None:
    await self.sql("SELECT public.lock_cash_account_company(:c)", c=self.owner.company_id)

  async def take(self, table: str, row_id: UUID) -> None:
    """The row is free: whoever waits on the company lock holds none yet."""
    assert await scalar(self.session, f"SELECT id FROM {table} WHERE id = :id FOR UPDATE NOWAIT", id=row_id) == row_id

  async def journal(self, entry_id: Any) -> dict[str, Any]:
    [row] = await rows(
      self.session,
      "SELECT status, voucher_number, bank_booking_context AS context FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid)",
      id=str(entry_id),
    )
    return row

  async def bank_lines(self, entry_id: Any) -> list[tuple[str, Decimal, Decimal]]:
    found = await rows(
      self.session,
      """SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines
         WHERE journal_entry_id = CAST(CAST(:id AS text) AS uuid) AND account_number LIKE '19%' ORDER BY account_number""",
      id=str(entry_id),
    )
    return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in found]

  async def count(self, table: str) -> int:
    return await scalar(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=self.owner.company_id)

  async def transaction(self, column: str) -> Any:
    return await scalar(self.session, f"SELECT {column} FROM transactions WHERE id = :id", id=self.tx_id)


async def set_up(session: AsyncSession) -> World:
  owner = await seed_company(session)
  ids = {"c": owner.company_id, "u": owner.user_id}
  connection_id, supplier_id, customer_id = uuid4(), uuid4(), uuid4()
  supplier_invoice_id, customer_invoice_id, claim_id = uuid4(), uuid4(), uuid4()

  async def sql(statement: str, **params: Any) -> None:
    await session.execute(text(statement), {**ids, **params})

  await sql(
    """INSERT INTO bank_connections(id, company_id, user_id, session_id, status, accounts_data)
       VALUES (:id, :c, :u, 'pg-atomic-session', 'active', CAST(:a AS jsonb))""",
    id=connection_id,
    a=json.dumps([{"uid": UID, "currency": "SEK", "iban": IBAN, "ledger_account": "1931", "enabled": True}]),
  )
  keeper_id = UUID(await insert_cash_account(session, owner.company_id, "1930", iban=IBAN))
  twin_id = uuid4()
  await sql(
    """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, iban, bank_connection_id, external_uid)
       SELECT :id, :c, '1931', 'SEK', :iban, :b, :uid WHERE CAST(:u AS uuid) IS NOT NULL""",
    id=twin_id,
    iban=IBAN,
    b=connection_id,
    uid=UID,
  )
  tx_id = UUID(await insert_transaction(session, owner.company_id, owner.user_id, amount=-25, description="PG atomic source", cash_account_id=twin_id))
  for number, account_class, account_type, normal_balance in ACCOUNTS:
    await sql(
      """INSERT INTO chart_of_accounts(user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
         VALUES (:u, :c, :n, 'PG bank booking', :k, :t, :b)""",
      n=number,
      k=account_class,
      t=account_type,
      b=normal_balance,
    )
  await sql(
    "INSERT INTO suppliers(id, user_id, company_id, name, supplier_type, country) VALUES (:id, :u, :c, 'PG supplier', 'swedish_business', 'SE')",
    id=supplier_id,
  )
  await sql(
    """INSERT INTO supplier_invoices(id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge, is_credit_note)
       VALUES (:id, :u, :c, :s, 1, 'PG-1', '2026-06-01', '2026-07-01', '2026-06-01', 'approved', 'SEK', 25, 0, 25, 0, 25, 'standard_25', false, false)""",
    id=supplier_invoice_id,
    s=supplier_id,
  )
  await sql(
    "INSERT INTO customers(id, user_id, company_id, name, customer_type, country) VALUES (:id, :u, :c, 'PG customer', 'swedish_business', 'SE')",
    id=customer_id,
  )
  await sql(
    """INSERT INTO invoices(id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount,
         total, paid_amount, remaining_amount, vat_treatment)
       VALUES (:id, :u, :c, :cu, 'PG-1', '2026-06-01', '2026-07-01', 'sent', 'SEK', 25, 0, 25, 0, 25, 'standard_25')""",
    id=customer_invoice_id,
    cu=customer_id,
  )
  await sql(
    """INSERT INTO expense_claims(id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account,
         liability_account, status)
       VALUES (:id, :c, :u, 'PG claimant', 'PG claim', '2026-06-01', 25, 0, '5410', '2893', 'registered')""",
    id=claim_id,
  )
  return World(session, owner, connection_id, keeper_id, twin_id, tx_id, supplier_invoice_id, customer_invoice_id, claim_id)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestSourceAndSettlement:
  async def test_resolves_a_bound_legacy_source_without_currency_as_sek(self, w: World) -> None:
    await w.sql("UPDATE transactions SET currency = null WHERE id = :id", id=w.tx_id)
    result = await w.book("bulk")
    assert result["ok"] is True
    assert (await w.journal(result["journal_entry_id"]))["context"][0]["currency"] == "SEK"
    assert await w.bank_lines(result["journal_entry_id"]) == [("1931", 0, 25)]

  @pytest.mark.parametrize("role", ["owner", "member", "viewer", "stranger"])
  async def test_checks_access_to_source_capture(self, w: World, role: str) -> None:
    if role in ("member", "viewer"):
      await w.sql("UPDATE company_members SET role = :r WHERE company_id = :c", r=role, c=w.owner.company_id)
    await as_user(w.session, uuid4() if role == "stranger" else w.owner.user_id)
    captured = capture_bank_booking_context(w.session, w.owner.company_id, [w.tx_id])
    if role in ("owner", "member"):
      assert (await captured)[0]["transaction_id"] == str(w.tx_id)
    else:
      assert (await refusal(w.session, captured)).code == "42501"

  @pytest.mark.parametrize(("kind", "code"), [("empty", "22023"), ("null-id", "22023"), ("duplicate", "22023"), ("missing", "PT409")])
  async def test_refuses_invalid_source_identifiers(self, w: World, kind: str, code: str) -> None:
    ids = {"empty": [], "null-id": [None], "duplicate": [w.tx_id, w.tx_id], "missing": [uuid4()]}[kind]
    assert (await refusal(w.session, capture_bank_booking_context(w.session, w.owner.company_id, ids))).code == code

  @pytest.mark.parametrize("mode", MODES)
  async def test_posts_on_the_bound_ledger_and_retains_its_source_snapshot(self, w: World, mode: Mode) -> None:
    result = await w.book(mode)
    assert result["ok"] is True
    assert await w.bank_lines(result["journal_entry_id"]) == [("1931", 0, 25)]
    source = {
      "transaction_id": str(w.tx_id),
      "cash_account_id": str(w.twin_id),
      "settlement_account": "1931",
      "date": DATE,
      "amount": -25,
      "currency": "SEK",
    }
    assert subset(await w.journal(result["journal_entry_id"]), {"status": "posted", "voucher_number": 1, "context": [source]})

  async def test_uses_the_bound_ledger_for_customer_batch_receipts_too(self, w: World) -> None:
    await w.sql("UPDATE transactions SET amount = 25 WHERE id = :id", id=w.tx_id)
    result = await w.batch({"kind": "customer_invoice", "invoice_id": str(w.customer_invoice_id), "amount": 25})
    assert result["ok"] is True
    assert await w.bank_lines(result["journal_entry_id"]) == [("1931", 25, 0)]
    assert (await w.journal(result["journal_entry_id"]))["context"][0]["transaction_id"] == str(w.tx_id)

  @pytest.mark.parametrize("mode", ["bulk", "payout"])
  async def test_rolls_back_every_write_when_submitted_bank_lines_use_another_account(self, w: World, mode: Mode) -> None:
    async with w.session.begin_nested() as savepoint:
      assert await conflict(w.book(mode, "1930")) == ("PT409", "BANK_BOOKING_SETTLEMENT_CHANGED")
      await savepoint.rollback()
    assert [await w.count(table) for table in ("journal_entries", "voucher_sequences")] == [0, 0]
    [claim] = await rows(w.session, "SELECT status, payout_batch_id FROM expense_claims WHERE id = :id", id=w.claim_id)
    assert claim == {"status": "registered", "payout_batch_id": None}
    assert await w.transaction("journal_entry_id") is None

  @pytest.mark.parametrize(("kind", "ledger"), [("missing", "1930"), ("ambiguous", "1930"), ("sole", "1931")])
  async def test_keeps_the_cash_account_fallback_for_unbound_sources(self, w: World, kind: str, ledger: str) -> None:
    await w.sql("UPDATE transactions SET cash_account_id = null WHERE id = :id", id=w.tx_id)
    if kind == "missing":
      await w.sql("DELETE FROM cash_accounts WHERE company_id = :c", c=w.owner.company_id)
    if kind == "sole":
      await w.sql("DELETE FROM cash_accounts WHERE id = :id", id=w.keeper_id)
    result = await w.book("batch")
    assert result["ok"] is True
    assert await w.bank_lines(result["journal_entry_id"]) == [(ledger, 0, 25)]
    assert (await w.journal(result["journal_entry_id"]))["context"][0]["cash_account_id"] is None

  async def test_refuses_an_existing_voucher_whose_total_matches_but_whose_bank_account_differs(self, w: World) -> None:
    entry_id = await insert_draft_journal_entry(w.session, w.owner, description="PG existing voucher")
    await insert_lines(w.session, entry_id, [Line("1930", credit_amount=25), Line("2999", debit_amount=25)])
    await journal_rpc.commit_journal_entry(w.session, w.owner.company_id, entry_id)
    assert (await refusal(w.session, w.bulk([w.tx_id], existing=entry_id))).code == "PT409"
    assert await scalar(w.session, "SELECT count(*) FROM transaction_voucher_links WHERE transaction_id = :t", t=w.tx_id) == 0
    assert (await w.journal(entry_id))["status"] == "posted"

  async def test_checks_amounts_per_bank_account_when_the_combined_19xx_total_is_correct(self, w: World) -> None:
    other_cash = await insert_cash_account(w.session, w.owner.company_id, "1932")
    other_tx = UUID(await insert_transaction(w.session, w.owner.company_id, w.owner.user_id, amount=-25, cash_account_id=other_cash))

    def split(amount: int) -> Awaitable[dict[str, Any]]:
      return w.bulk([w.tx_id, other_tx], bank_line("1931", credit=amount), bank_line("1932", credit=50 - amount), bank_line("2999", debit=50))

    assert (await refusal(w.session, split(40))).code == "PT409"
    result = await split(25)
    assert result["ok"] is True
    assert len((await w.journal(result["journal_entry_id"]))["context"]) == 2


# ── Races: two connections that really commit ─────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "atomic_bank_booking") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_atomic_bank_booking") as engine:
    yield engine


@dataclass(slots=True)
class Race:
  engine: AsyncEngine
  first: World
  second: World
  pending: asyncio.Task[Any] | None = None

  async def blocked(self, call: Awaitable[Any]) -> asyncio.Task[Any]:
    """Start the second connection's call and see it wait on a database lock."""
    pid = await backend_pid(self.second.session)
    self.pending = asyncio.ensure_future(call)
    await wait_blocked(self.engine, pid)
    return self.pending


@asynccontextmanager
async def race(engine: AsyncEngine, world: World) -> AsyncIterator[Race]:
  """Two connections on the committed world; whatever happens, the waiting call is let go before they close."""
  async with AsyncSession(engine, expire_on_commit=False) as first, AsyncSession(engine, expire_on_commit=False) as second:
    running = Race(engine, world.on(first), world.on(second))
    try:
      yield running
    finally:
      await first.rollback()
      if running.pending is not None:
        await asyncio.gather(running.pending, return_exceptions=True)
      await second.rollback()


@pytest_asyncio.fixture
async def committed(scratch_engine: AsyncEngine) -> World:
  async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
    world = await set_up(seed)
    await seed.commit()
  return world


@pytest_asyncio.fixture
async def depreciation(scratch_engine: AsyncEngine, committed: World) -> tuple[UUID, UUID]:
  """An asset and its year-end depreciation draft."""
  owner, asset_id = committed.owner, uuid4()
  async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
    await seed.execute(
      text("""INSERT INTO assets(id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months,
                depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)
              VALUES (:id, :u, :c, 'PG coordination asset', 'equipment', '2026-01-01', 1000, 0, 60, 'linear', '1220', '1229', '7832')"""),
      {"id": asset_id, "u": owner.user_id, "c": owner.company_id},
    )
    entry_id = await insert_draft_journal_entry(seed, owner, description="PG history lock", source_type="year_end")
    await insert_lines(seed, entry_id, [Line("7832", debit_amount=25), Line("1229", credit_amount=25)])
    await seed.commit()
  return asset_id, entry_id


def ledger_writer(w: World, kind: str, asset_id: UUID, entry_id: UUID) -> Awaitable[Any]:
  session, company_id, period_id = w.session, w.owner.company_id, w.owner.fiscal_period_id
  if kind == "depreciation":
    return commit_asset_depreciation(session, company_id, str(asset_id), str(entry_id), str(period_id), 25, 0, None)
  if kind == "disposal":
    scrap = {"asset_id": str(asset_id), "fiscal_period_id": str(period_id), "disposal_type": "scrap", "disposed_at": DATE}
    amounts = {"disposed_proceeds": 0, "proceeds_vat": 0, "vat_treatment": None, "current_depreciation": 0, "jamkning_amount": 0}
    unadjusted = dict.fromkeys(
      (
        "jamkning_direction",
        "jamkning_remaining_years",
        "jamkning_total_years",
        "jamkning_original_input_vat",
        "jamkning_original_deduction_percent",
        "jamkning_new_deduction_percent",
      )
    )
    return journal_rpc.commit_asset_disposal(session, company_id, None, {**scrap, **amounts, **unadjusted})
  if kind == "opening-balance":
    return commit_opening_balance_replacement(
      session, company_id, str(period_id), str(uuid4()), w.owner.user_id, "2026-01-01", "PG replacement", "A", []
    )
  if kind == "inline-correction":
    return journal_rpc.correct_entry_lines_inline(session, company_id, entry_id, [uuid4()], [], w.owner.user_id)
  if kind == "primary":
    return make_cash_account_primary(session, company_id, w.twin_id)
  return set_cash_account_primary(session, company_id, w.twin_id)


def voucher_linker(w: World, kind: str, voucher_id: UUID) -> Awaitable[Any]:
  owner = w.owner
  if kind == "customer":
    return link_invoice_to_voucher_rpc(w.session, w.customer_invoice_id, voucher_id, owner.user_id, owner.company_id)
  if kind == "supplier":
    return link_supplier_invoice_to_voucher(w.session, w.supplier_invoice_id, voucher_id, owner.user_id, owner.company_id)
  if kind == "supplier-evidence":
    return attach_supplier_invoice_settlement_voucher(w.session, w.supplier_invoice_id, voucher_id, owner.user_id, owner.company_id, None, False)
  return relink_stranded_transactions(w.session, owner.company_id, False, False, {"type": "user", "id": str(owner.user_id)}, uuid4())


class TestBookingAndPromotionRaces:
  @pytest.mark.parametrize("kind", ["depreciation", "disposal", "opening-balance", "inline-correction", "primary", "system-primary"])
  async def test_takes_the_company_lock_before_business_rows(
    self, scratch_engine: AsyncEngine, committed: World, depreciation: tuple[UUID, UUID], kind: str
  ) -> None:
    asset_id, entry_id = depreciation
    async with race(scratch_engine, committed) as r:
      await r.first.lock_company()
      pending = await r.blocked(ledger_writer(r.second, kind, asset_id, entry_id))
      await r.first.take("assets", asset_id)
      await r.first.take("journal_entries", entry_id)
      await r.first.take("fiscal_periods", committed.owner.fiscal_period_id)
      await r.first.take("cash_accounts", committed.twin_id)
      await r.first.session.commit()
      if kind in ("opening-balance", "inline-correction"):
        await pending_refusal(pending)
      else:
        await pending

  @pytest.mark.parametrize("mode", MODES)
  async def test_takes_the_company_lock_before_source_and_invoice_locks(self, scratch_engine: AsyncEngine, committed: World, mode: Mode) -> None:
    async with race(scratch_engine, committed) as r:
      await r.first.lock_company()
      pending = await r.blocked(r.second.book(mode))
      # A transaction-first writer would already own this row, and deadlock when a repair holding the company lock reaches it.
      await r.first.take("transactions", committed.tx_id)
      await r.first.take("supplier_invoices", committed.supplier_invoice_id)
      await r.first.take("expense_claims", committed.claim_id)
      await r.first.session.commit()
      assert (await pending)["ok"] is True

  @pytest.mark.parametrize("kind", ["customer", "supplier", "supplier-evidence", "sie-relink"])
  async def test_takes_the_company_lock_before_the_voucher_link_invoice_lock(self, scratch_engine: AsyncEngine, committed: World, kind: str) -> None:
    voucher_id = uuid4()
    async with race(scratch_engine, committed) as r:
      await r.first.lock_company()
      pending = await r.blocked(voucher_linker(r.second, kind, voucher_id))
      await r.first.take("invoices", committed.customer_invoice_id)
      await r.first.take("supplier_invoices", committed.supplier_invoice_id)
      await r.first.take("transactions", committed.tx_id)
      # The company comes before the voucher's advisory lock as well as the row locks.
      advisory = "SELECT pg_try_advisory_xact_lock(hashtextextended('si-settlement-voucher:' || CAST(:v AS text), 0))"
      assert await scalar(r.first.session, advisory, v=str(voucher_id)) is True
      await r.first.session.commit()
      answer = await pending
      assert answer == [] if kind == "sie-relink" else answer["ok"] is False

  async def test_a_relink_dry_run_does_not_wait_on_the_company_lock(self, scratch_engine: AsyncEngine, committed: World) -> None:
    async with race(scratch_engine, committed) as r:
      await r.first.lock_company()
      await r.second.sql("SET LOCAL lock_timeout = '1s'")
      assert await relink_stranded_transactions(r.second.session, committed.owner.company_id) == []

  @pytest.mark.parametrize("mode", MODES)
  async def test_rechecks_the_booking_after_promotion_wins_the_lock(self, scratch_engine: AsyncEngine, committed: World, mode: Mode) -> None:
    async with race(scratch_engine, committed) as r:
      assert (await r.first.promote())["moved"] == 1
      pending = await r.blocked(r.second.book(mode))
      await r.first.session.commit()
      if mode == "batch":
        result = await pending
        assert result["ok"] is True
        await r.second.session.commit()
        assert await r.first.bank_lines(result["journal_entry_id"]) == [("1930", 0, 25)]
      else:
        assert (await conflict(pending))[0] == "PT409"
        await r.second.session.rollback()
        assert await r.first.count("journal_entries") == 0
      assert await r.first.transaction("cash_account_id") == committed.keeper_id

  @pytest.mark.parametrize("mode", MODES)
  async def test_preserves_the_source_when_booking_wins_the_lock(self, scratch_engine: AsyncEngine, committed: World, mode: Mode) -> None:
    async with race(scratch_engine, committed) as r:
      booked = await r.first.book(mode)
      assert booked["ok"] is True
      pending = await r.blocked(r.second.promote())
      await r.first.session.commit()
      assert subset(await pending, {"moved": 0, "retired": [{"id": str(committed.twin_id), "outcome": "demoted-to-manual"}]})
      await r.second.session.commit()
      assert await r.first.transaction("cash_account_id") == committed.twin_id
      assert await r.first.bank_lines(booked["journal_entry_id"]) == [("1931", 0, 25)]
