"""src/lib/invoices/__tests__/voucher-matching.pg.test.ts (invoicing.api.14, at the pin f55bc8614): the link-invoice-
voucher feature's DB-side guards and the atomic link_invoice_to_voucher RPC (audit C2), against invoicing's port of
the RPC (api.invoices.voucher_matching.link_invoice_to_voucher_rpc).

Accounted's direct pool queries (no JWT) are sessions without an acting user, the trusted service path. The concurrent
cases need two transactions that really overlap, so they run on a scratch database of this module's own where each call
commits (the `session` fixture is one rolled-back transaction). The supplier-side payment-date case calls purchasing's
link_supplier_invoice_to_voucher, still a stub: it waits for it (needs_stub) and runs unchanged once it lands.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

_VOUCHER = count(1)


async def seed_customer(session: AsyncSession, s: Seeded) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  return customer_id


async def seed_invoice(session: AsyncSession, s: Seeded, customer_id: UUID, total: int = 1000, status: str = "sent") -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
                            vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :n, DATE '2026-04-01', DATE '2026-05-01', 'SEK', :t, 0, :t, 'standard_25', 25, :status, 0, :t)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "customer": customer_id, "n": f"F-{str(invoice_id)[:8]}", "t": total, "status": status},
  )
  return invoice_id


async def seed_voucher_debit_credit(session: AsyncSession, s: Seeded, debit_account: str, credit_account: str, amount: int = 1000) -> UUID:
  """A posted, balanced voucher dated 2026-05-05: one debit line and one credit line."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :p, :n, 'A', DATE '2026-05-05', 'Inbetalning', 'manual', 'draft')
    """),
    {"id": entry_id, "u": s.user_id, "c": s.company_id, "p": s.fiscal_period_id, "n": next(_VOUCHER)},
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
      VALUES (:e, :d, :a, 0, 0), (:e, :c, 0, :a, 1)
    """),
    {"e": entry_id, "d": debit_account, "c": credit_account, "a": amount},
  )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return entry_id


async def seed_posted_voucher(session: AsyncSession, s: Seeded, amount: int = 1000) -> UUID:
  """An inbetalning: Dr 1930 / Cr 1510."""
  return await seed_voucher_debit_credit(session, s, "1930", "1510", amount)


async def set_cash_method(session: AsyncSession, s: Seeded) -> None:
  """Kontantmetoden: the link keys on the 19xx debit."""
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, accounting_method) VALUES (:c, :u, 'cash')
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'cash'
    """),
    {"c": s.company_id, "u": s.user_id},
  )


async def insert_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, voucher_id: UUID | None, amount: int = 1000, day: str = "2026-05-05") -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :i, CAST(CAST(:d AS text) AS date), :a, 'SEK', :je)
    """),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": day, "a": amount, "je": voucher_id},
  )


async def scalar(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one()


async def invoice_state(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :id"), {"id": invoice_id})
  return dict(row.mappings().one())


async def link(session: AsyncSession, s: Seeded, invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, s.user_id, s.company_id, None)


# ── link_invoice_voucher pg-real guards ──────────────────────────────────────────────────────────────────────────


class TestLinkInvoiceVoucherGuards:
  async def test_partial_unique_index_blocks_linking_the_same_voucher_to_the_same_invoice_twice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s))
    voucher_id = await seed_posted_voucher(session, s)
    await insert_payment(session, s, invoice_id, voucher_id)
    with pytest.raises(IntegrityError) as raised:
      async with session.begin_nested():
        await insert_payment(session, s, invoice_id, voucher_id)
    assert raised.value.orig is not None and getattr(raised.value.orig, "sqlstate", None) == "23505"

  async def test_one_voucher_can_be_linked_to_multiple_distinct_invoices(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await seed_customer(session, s)
    invoice_a = await seed_invoice(session, s, customer_id, 500)
    invoice_b = await seed_invoice(session, s, customer_id, 500)
    voucher_id = await seed_posted_voucher(session, s, 1000)
    await insert_payment(session, s, invoice_a, voucher_id, 500)
    await insert_payment(session, s, invoice_b, voucher_id, 500)
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE journal_entry_id = :je", je=voucher_id) == 2

  async def test_partial_unique_index_does_not_collide_when_journal_entry_id_is_null(self, session: AsyncSession) -> None:
    # Two payment rows with no journal_entry_id and no transaction_id: the partial index excludes them.
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s))
    await insert_payment(session, s, invoice_id, None, 500, "2026-05-05")
    await insert_payment(session, s, invoice_id, None, 500, "2026-05-06")
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 2

  async def test_link_invoice_voucher_passes_the_operation_type_check_constraint(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s))
    voucher_id = await seed_posted_voucher(session, s)
    op_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO pending_operations (id, user_id, company_id, operation_type, title, params, preview_data, status, risk_level)
        VALUES (:id, :u, :c, 'link_invoice_voucher', 'test', CAST(:params AS jsonb), CAST(:preview AS jsonb), 'pending', 'medium')
      """),
      {
        "id": op_id,
        "u": s.user_id,
        "c": s.company_id,
        "params": f'{{"invoice_id": "{invoice_id}", "journal_entry_id": "{voucher_id}"}}',
        "preview": '{"voucher_label": "A-1"}',
      },
    )
    assert await scalar(session, "SELECT status FROM pending_operations WHERE id = :id", id=op_id) == "pending"

  async def test_linking_a_voucher_whose_period_is_locked_does_not_trigger_enforce_period_lock(self, session: AsyncSession) -> None:
    # The period must be open while the voucher is seeded (enforce_period_lock fires on INSERT): close it afterwards.
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s))
    voucher_id = await seed_posted_voucher(session, s)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    # The link writes only invoice_payments and invoices, neither gated by enforce_period_lock.
    await insert_payment(session, s, invoice_id, voucher_id)
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 1


# ── link_invoice_to_voucher RPC: atomic customer link (audit C2) ─────────────────────────────────────────────────


class TestLinkInvoiceToVoucherRpc:
  async def test_links_a_full_payment_invoice_advanced_and_payment_row_in_one_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 1000)
    voucher_id = await seed_posted_voucher(session, s, 1000)

    result = await link(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"], result["paid_amount"], result["remaining_amount"]) == (True, "paid", 1000, 0)

    state = await invoice_state(session, invoice_id)
    assert (state["status"], state["paid_amount"], state["remaining_amount"]) == ("paid", 1000, 0)
    assert await scalar(session, "SELECT paid_at = TIMESTAMPTZ '2026-05-05 12:00:00+00' FROM invoices WHERE id = :i", i=invoice_id) is True
    rows = await session.execute(
      text("SELECT amount, payment_date = DATE '2026-05-05' AS on_date FROM invoice_payments WHERE invoice_id = :i AND journal_entry_id = :je"),
      {"i": invoice_id, "je": voucher_id},
    )
    [payment] = rows.mappings().all()
    assert (payment["amount"], payment["on_date"]) == (1000, True)

  async def test_links_a_partial_payment_as_partially_paid_with_the_right_remaining(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 1000)
    voucher_id = await seed_posted_voucher(session, s, 400)
    result = await link(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"], result["paid_amount"], result["remaining_amount"]) == (True, "partially_paid", 400, 600)

  async def test_rejects_overpayment_and_leaves_the_invoice_completely_untouched(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 1000)
    voucher_id = await seed_posted_voucher(session, s, 1500)
    result = await link(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    state = await invoice_state(session, invoice_id)
    assert (state["status"], state["paid_amount"], state["remaining_amount"]) == ("sent", 0, 1000)
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 0

  async def test_rejects_re_linking_the_same_voucher_to_the_same_invoice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 2000)
    voucher_id = await seed_posted_voucher(session, s, 1000)
    assert (await link(session, s, invoice_id, voucher_id))["ok"] is True
    second = await link(session, s, invoice_id, voucher_id)
    assert (second["ok"], second["code"]) == (False, "LINK_VOUCHER_ALREADY_LINKED")
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 1


async def claim_sale_verifikat(session: AsyncSession, invoice_id: UUID, voucher_id: UUID) -> None:
  await session.execute(text("UPDATE invoices SET journal_entry_id = :v WHERE id = :i"), {"v": voucher_id, "i": invoice_id})


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "voucher_matching") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  yield eng
  await eng.dispose()


async def test_regression_the_c2_race_two_concurrent_full_payment_links_exactly_one_wins(scratch_engine: AsyncEngine) -> None:
  """Two vouchers, each covering the full remaining, racing on one invoice from separate connections. The FOR UPDATE
  lock serializes them: the loser sees remaining 0 and gets FULLY_PAID, never paid_amount 2000."""
  sessions = async_sessionmaker(scratch_engine, expire_on_commit=False)
  async with sessions() as seed, seed.begin():
    s = await seed_company(seed)
    invoice_id = await seed_invoice(seed, s, await seed_customer(seed, s), 1000)
    voucher_a = await seed_posted_voucher(seed, s, 1000)
    voucher_b = await seed_posted_voucher(seed, s, 1000)

  first_locked = asyncio.Event()

  async def call(voucher_id: UUID, hold: bool) -> dict[str, Any]:
    async with sessions() as session, session.begin():
      result = await link(session, s, invoice_id, voucher_id)
      if hold:
        # Keep the invoice row lock while the other caller arrives, so the two links really overlap.
        first_locked.set()
        await asyncio.sleep(0.3)
      return result

  async def second() -> dict[str, Any]:
    await first_locked.wait()
    return await call(voucher_b, hold=False)

  results = await asyncio.gather(call(voucher_a, hold=True), second())

  winners = [r for r in results if r["ok"]]
  losers = [r for r in results if not r["ok"]]
  assert (len(winners), len(losers)) == (1, 1)
  assert losers[0]["code"] == "LINK_VOUCHER_INVOICE_FULLY_PAID"
  async with sessions() as check:
    state = await invoice_state(check, invoice_id)
    assert (state["status"], state["paid_amount"], state["remaining_amount"]) == ("paid", 1000, 0)
    assert await scalar(check, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 1


# ── link_invoice_to_voucher RPC: kontantmetoden (19xx debit) ─────────────────────────────────────────────────────


class TestInvoicesSaleVerifikatUniqueness:
  async def test_lets_only_one_invoice_claim_a_sale_verifikat_including_under_concurrent_registration(self, scratch_engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(scratch_engine, expire_on_commit=False)
    async with sessions.begin() as setup:
      s = await seed_company(setup)
      customer_id = await seed_customer(setup, s)
      invoices = [await seed_invoice(setup, s, customer_id) for _ in range(2)]
      voucher_id = await seed_posted_voucher(setup, s)

    async def claim(invoice_id: UUID) -> None:
      async with sessions.begin() as session:
        await claim_sale_verifikat(session, invoice_id, voucher_id)

    results = await asyncio.gather(*(claim(i) for i in invoices), return_exceptions=True)
    rejected = [r for r in results if isinstance(r, BaseException)]
    assert len(rejected) == 1
    assert isinstance(rejected[0], IntegrityError)
    assert getattr(rejected[0].orig, "sqlstate", None) == "23505"
    async with sessions() as session:
      assert await scalar(session, "SELECT count(*) FROM invoices WHERE journal_entry_id = :v", v=voucher_id) == 1

  async def test_names_the_sale_verifikat_index_when_an_existing_register_row_loses_the_race(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await seed_customer(session, s)
    first, second = await seed_invoice(session, s, customer_id), await seed_invoice(session, s, customer_id)
    voucher_id = await seed_posted_voucher(session, s)
    await claim_sale_verifikat(session, first, voucher_id)
    with pytest.raises(IntegrityError, match="idx_invoices_journal_entry_id_unique") as raised:
      async with session.begin_nested():
        await claim_sale_verifikat(session, second, voucher_id)
    assert getattr(raised.value.orig, "sqlstate", None) == "23505"


class TestLinkInvoiceToVoucherRpcCashMethod:
  async def test_cash_method_links_against_the_1930_debit_of_a_receipt_voucher(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await set_cash_method(session, s)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 1000)
    # Cash receipt: debit 1930 (bank) / credit 3001 (revenue), no receivable.
    voucher_id = await seed_voucher_debit_credit(session, s, "1930", "3001", 1000)
    result = await link(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"], result["paid_amount"], result["remaining_amount"]) == (True, "paid", 1000, 0)
    amounts = await session.execute(
      text("SELECT amount FROM invoice_payments WHERE invoice_id = :i AND journal_entry_id = :je"), {"i": invoice_id, "je": voucher_id}
    )
    assert amounts.scalars().all() == [Decimal(1000)]

  async def test_cash_method_rejects_a_voucher_with_no_bank_cash_debit(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await set_cash_method(session, s)
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 1000)
    # An AR-clearing voucher (Dr 1510 / Cr 3001): valid on accrual, but on cash there is no 19xx debit.
    voucher_id = await seed_voucher_debit_credit(session, s, "1510", "3001", 1000)
    result = await link(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_NO_AR_CREDIT")
    state = await invoice_state(session, invoice_id)
    assert (state["status"], state["paid_amount"]) == ("sent", 0)

  async def test_accrual_default_no_settings_row_still_keys_on_the_1510_credit(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await scalar(session, "SELECT count(*) FROM company_settings WHERE company_id = :c", c=s.company_id) == 0
    invoice_id = await seed_invoice(session, s, await seed_customer(session, s), 1000)
    voucher_id = await seed_posted_voucher(session, s, 1000)
    result = await link(session, s, invoice_id, voucher_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")


# ── link_supplier_invoice_to_voucher RPC: payment date ──────────────────────────────────────────────────────────


@pytest.mark.needs_stub("api.supplier_invoices.service.link_supplier_invoice_to_voucher")
async def test_link_supplier_invoice_to_voucher_anchors_paid_at_at_utc_noon_on_the_voucher_entry_date(session: AsyncSession) -> None:
  s = await seed_company(session)
  supplier_id, supplier_invoice_id = uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  arrival = int(str(supplier_invoice_id)[:8], 16) % 2_000_000_000
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
                                     status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge,
                                     is_credit_note)
      VALUES (:id, :u, :c, :s, :a, :n, DATE '2026-04-01', DATE '2026-05-01', DATE '2026-04-01', 'approved', 'SEK', 1000, 0, 1000, 0, 1000,
              'standard_25', false, false)
    """),
    {"id": supplier_invoice_id, "u": s.user_id, "c": s.company_id, "s": supplier_id, "a": arrival, "n": f"LF-{str(supplier_invoice_id)[:8]}"},
  )
  voucher_id = await seed_voucher_debit_credit(session, s, "2440", "1930", 1000)

  result = await supplier_invoices_service.link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, s.user_id, s.company_id, None)
  assert (result["ok"], result["invoice_status"]) == (True, "paid")
  assert await scalar(session, "SELECT paid_at = TIMESTAMPTZ '2026-05-05 12:00:00+00' FROM supplier_invoices WHERE id = :i", i=supplier_invoice_id) is True
  rows = await session.execute(
    text("""
      SELECT payment_date = DATE '2026-05-05' AS on_date FROM supplier_invoice_payments WHERE supplier_invoice_id = :i AND journal_entry_id = :je
    """),
    {"i": supplier_invoice_id, "je": voucher_id},
  )
  assert rows.scalars().all() == [True]
