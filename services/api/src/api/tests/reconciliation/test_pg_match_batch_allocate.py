"""Port of tests/pg/match-batch-allocate.pg.test.ts: the match_batch_allocate RPC (20260529120100, latest body
20260824120000's öre settlement under the later series, dimension and settlement-account bodies), now
api.reconciliation.match_batch_allocate.

- 1 bank tx -> N supplier invoices: ONE verifikat with N x Dr 2440 + 1 x Cr 1930 and N payment rows on it.
- Per-invoice paid_amount / remaining_amount / status advance; paid_at is UTC noon of the bank date.
- BATCH_OVERSHOOT for a >= 1 kr excess (no partial state); a sub-krona excess is öresavrundning (#1717).
- A sub-krona |remaining - allocation| settles the invoice in full with a 3740 line carrying the residual (#1717).
- The refusals: unauthorized, already booked, direction mismatch, duplicate allocation, mixed kinds, below tx.

Accounted called the RPC inside withUserContext (auth.uid() = the owner); here the call runs as_user, the session's
acting user. Banking's bank-booking helpers are installed from bank_booking_fakes while they are stubs.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT, MAX_ROWS_PER_REQUEST
from api.reconciliation.service import match_batch_allocate
from api.tests.fixtures.pg import Line, as_user, insert_posted_journal_entry, insert_user
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import (
  fetch_lines,
  insert_bank_transaction,
  insert_customer,
  insert_customer_invoice,
  insert_supplier,
  insert_supplier_invoice,
  one,
  seed_tenant,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]


async def call(session: AsyncSession, user_id: UUID, company_id: UUID, tx_id: UUID, allocations: list[dict[str, Any]]) -> dict[str, Any]:
  async with as_user(session, user_id, company_id):
    return await match_batch_allocate(session, tx_id, allocations, company_id)


def supplier(si: UUID, amount: Any) -> dict[str, Any]:
  return {"kind": "supplier_invoice", "supplier_invoice_id": str(si), "amount": amount}


def customer(invoice_id: UUID, amount: Any) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": amount}


def assert_balanced(rows: list[dict[str, Any]]) -> None:
  assert sum(r["debit_amount"] for r in rows) == sum(r["credit_amount"] for r in rows)


def find(rows: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(r for r in rows if r["account_number"] == account)


class TestMatchBatchAllocate:
  async def test_builds_a_single_combined_verifikat_for_1_tx_to_3_supplier_invoices(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    sup = await insert_supplier(session, s)
    si1 = await insert_supplier_invoice(session, s, sup, 2000)
    si2 = await insert_supplier_invoice(session, s, sup, 3000)
    si3 = await insert_supplier_invoice(session, s, sup, 1500)
    tx_id = await insert_bank_transaction(session, s, -6500, date="2026-06-05")

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si1, 2000), supplier(si2, 3000), supplier(si3, 1500)])

    assert result["ok"] is True
    assert result["journal_entry_id"]
    assert result["voucher_number"] > 0
    assert result["total_allocated"] == 6500
    assert result["leftover"] == 0
    assert len(result["allocations"]) == 3

    # One verifikat with N+1 lines (3 x Dr 2440 + 1 x Cr 1930).
    lines = await fetch_lines(session, result["journal_entry_id"])
    assert len(lines) == 4
    ap_lines = [r for r in lines if r["account_number"] == "2440"]
    bank_lines = [r for r in lines if r["account_number"] == "1930"]
    assert len(ap_lines) == 3
    assert len(bank_lines) == 1
    assert bank_lines[0]["credit_amount"] == 6500
    assert sum(r["debit_amount"] for r in ap_lines) == 6500

    inv1 = await one(
      session,
      """SELECT status, paid_amount, remaining_amount, paid_at = TIMESTAMPTZ '2026-06-05 12:00:00+00' AS paid_at_matches
           FROM supplier_invoices WHERE id = :id""",
      id=si1,
    )
    assert inv1["status"] == "paid"
    assert inv1["paid_amount"] == 2000
    assert inv1["remaining_amount"] == 0
    assert inv1["paid_at_matches"] is True

    payments = (
      (
        await session.execute(
          text("""SELECT journal_entry_id, supplier_invoice_id, payment_date = DATE '2026-06-05' AS payment_date_matches
                    FROM supplier_invoice_payments WHERE transaction_id = :tx"""),
          {"tx": tx_id},
        )
      )
      .mappings()
      .all()
    )
    assert len(payments) == 3
    assert all(p["payment_date_matches"] for p in payments)
    je_ids = {str(p["journal_entry_id"]) for p in payments}
    assert je_ids == {result["journal_entry_id"]}

    # The transaction points at the verifikat; supplier_invoice_id stays NULL (multi).
    tx_row = await one(session, "SELECT journal_entry_id, supplier_invoice_id, is_business FROM transactions WHERE id = :id", id=tx_id)
    assert str(tx_row["journal_entry_id"]) == result["journal_entry_id"]
    assert tx_row["supplier_invoice_id"] is None
    assert tx_row["is_business"] is True

    # The samlingsverifikat carries the supplier-side source_type (PR #603).
    je = await one(session, "SELECT source_type FROM journal_entries WHERE id = CAST(:id AS uuid)", id=result["journal_entry_id"])
    assert je["source_type"] == "supplier_invoice_paid"

  async def test_anchors_customer_paid_at_at_utc_noon_on_the_bank_transaction_date(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    customer_id = await insert_customer(session, s)
    invoice_id = await insert_customer_invoice(session, s, customer_id, 1000)
    tx_id = await insert_bank_transaction(session, s, 1000, date="2026-06-07")

    result = await call(session, s.user_id, s.company_id, tx_id, [customer(invoice_id, 1000)])
    assert result["ok"] is True

    invoice = await one(session, "SELECT paid_at = TIMESTAMPTZ '2026-06-07 12:00:00+00' AS paid_at_matches FROM invoices WHERE id = :id", id=invoice_id)
    assert invoice["paid_at_matches"] is True
    payments = (
      (
        await session.execute(
          text("""SELECT payment_date = DATE '2026-06-07' AS payment_date_matches FROM invoice_payments
                   WHERE invoice_id = :i AND transaction_id = :tx"""),
          {"i": invoice_id, "tx": tx_id},
        )
      )
      .mappings()
      .all()
    )
    assert len(payments) == 1
    assert payments[0]["payment_date_matches"] is True

  async def test_rejects_with_batch_overshoot_when_allocation_exceeds_invoice_remaining_by_1_kr_or_more(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    tx_id = await insert_bank_transaction(session, s, -5000)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 5000)])

    assert result["ok"] is False
    assert result["code"] == "BATCH_OVERSHOOT"
    assert result["details"]["supplier_invoice_id"] == str(si)
    assert result["details"]["requested"] == 5000
    # No journal entry was created.
    assert (await one(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx_id))["journal_entry_id"] is None
    inv = await one(session, "SELECT paid_amount, remaining_amount FROM supplier_invoices WHERE id = :id", id=si)
    assert inv["paid_amount"] == 0
    assert inv["remaining_amount"] == 1000

  async def test_rejects_with_batch_overshoot_at_exactly_1_kr_excess_band_boundary(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    tx_id = await insert_bank_transaction(session, s, -1001)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 1001)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_OVERSHOOT"

  async def test_rejects_with_batch_unauthorized_when_caller_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    tx_id = await insert_bank_transaction(session, s, -1000)
    # A different user, never added to company_members for the company.
    outsider = await insert_user(session)

    result = await call(session, outsider, s.company_id, tx_id, [supplier(si, 1000)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_UNAUTHORIZED"

  async def test_rejects_with_batch_tx_already_booked_when_tx_already_has_a_je(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    # Pre-book the tx by linking it to a manual posted verifikat.
    existing = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=1,
      entry_date=date(2026, 6, 5),
      description="Manual",
      lines=(Line("1930", 0, 1000), Line("4010", 1000, 0)),
    )
    tx_id = await insert_bank_transaction(session, s, -1000)
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": existing, "id": tx_id})

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 1000)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_TX_ALREADY_BOOKED"

  async def test_rejects_with_batch_direction_mismatch_for_supplier_allocation_against_income_tx(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    # Positive tx (income): the wrong direction for a supplier_invoice allocation.
    tx_id = await insert_bank_transaction(session, s, 1000)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 1000)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_DIRECTION_MISMATCH"

  async def test_rejects_batch_duplicate_allocation_when_the_same_supplier_invoice_appears_twice(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    tx_id = await insert_bank_transaction(session, s, -800)

    # 400 each does not overshoot the 1000 remaining, but would write two payment rows for one invoice.
    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 400), supplier(si, 400)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_DUPLICATE_ALLOCATION"
    assert result["details"]["id"] == str(si)

  async def test_rejects_batch_mixed_kinds_unsupported_on_customer_plus_supplier_in_same_batch(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    invoice_id = await insert_customer_invoice(session, s, await insert_customer(session, s), 1000, number="F-001")
    # The mixed check fires before the direction check, so the code is MIXED_KINDS regardless of the sign.
    tx_id = await insert_bank_transaction(session, s, -2000)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 1000), customer(invoice_id, 1000)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_MIXED_KINDS_UNSUPPORTED"

  async def test_books_cross_currency_supplier_invoice_with_fx_diff_line_and_tx_abs_bank_line(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    # A USD invoice for $100 booked at 10.0 SEK/USD = 1000 SEK on 2440.
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 100)
    await session.execute(text("UPDATE supplier_invoices SET currency = 'USD', exchange_rate = 10.0, remaining_amount = 100 WHERE id = :id"), {"id": si})
    # The bank withdrew 1050 SEK (~10.5 SEK/USD): a 50 SEK loss on 7960.
    tx_id = await insert_bank_transaction(session, s, -1050, date="2026-06-05", currency="SEK")

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 1050)])
    assert result["ok"] is True
    assert len(result["allocations"]) == 1
    assert result["allocations"][0]["cross_currency"] is True
    assert result["allocations"][0]["status"] == "paid"

    lines = await fetch_lines(session, result["journal_entry_id"])
    # Dr 2440 1000 (booked SEK), Dr 7960 50 (FX loss), Cr 1930 1050 (the withdrawal).
    assert len(lines) == 3
    ap = find(lines, "2440")
    assert (ap["debit_amount"], ap["credit_amount"]) == (1000, 0)
    fx_loss = find(lines, "7960")
    assert (fx_loss["debit_amount"], fx_loss["credit_amount"]) == (50, 0)
    bank = find(lines, "1930")
    assert (bank["debit_amount"], bank["credit_amount"]) == (0, 1050)
    # The bank credit is tx_abs, not the AP total.
    assert bank["credit_amount"] == 1050

    # Settled in full, stored in the invoice currency.
    inv = await one(session, "SELECT status, paid_amount, remaining_amount FROM supplier_invoices WHERE id = :id", id=si)
    assert inv["status"] == "paid"
    assert inv["paid_amount"] == 100  # USD, not SEK
    assert inv["remaining_amount"] == 0

    # The payment row keeps the invoicing rate (10.0) and the payment-day rate (1050 / 100 = 10.5).
    pay = await one(session, "SELECT exchange_rate, payment_exchange_rate FROM supplier_invoice_payments WHERE supplier_invoice_id = :id", id=si)
    assert pay["exchange_rate"] == 10
    assert pay["payment_exchange_rate"] == Decimal("10.5")

    balance = await one(
      session,
      """SELECT COALESCE(SUM(debit_amount), 0) AS debits, COALESCE(SUM(credit_amount), 0) AS credits
           FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)""",
      je=result["journal_entry_id"],
    )
    assert balance["debits"] == balance["credits"]

  async def test_rejects_batch_amount_below_tx_when_allocations_sum_below_tx_abs(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    tx_id = await insert_bank_transaction(session, s, -1500)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 1000)])
    assert result["ok"] is False
    assert result["code"] == "BATCH_AMOUNT_BELOW_TX"
    assert result["details"]["allocated"] == 1000
    assert result["details"]["tx_amount_abs"] == 1500
    assert (await one(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx_id))["journal_entry_id"] is None


class TestOresavrundningSettlement:
  """#1717: a whole-krona settlement of an öre-bearing remaining (|diff| < 1 kr) settles the invoice in FULL: the AR/AP
  leg clears the whole remaining, 3740 carries the residual, status 'paid'. A diff of >= 1 kr keeps the partial."""

  async def test_customer_invoice_paid_a_whole_krona_short_settles_to_paid_with_dr_3740(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await insert_customer_invoice(session, s, await insert_customer(session, s), "1000.4")
    tx_id = await insert_bank_transaction(session, s, 1000)

    result = await call(session, s.user_id, s.company_id, tx_id, [customer(invoice_id, 1000)])
    assert result["ok"] is True
    assert result["allocations"][0]["status"] == "paid"
    assert result["allocations"][0]["paid_amount"] == Decimal("1000.4")
    assert result["allocations"][0]["remaining_amount"] == 0

    rows = await fetch_lines(session, result["journal_entry_id"])
    # Cr 1510 1000.40 (full remaining), Dr 3740 0.40, Dr 1930 1000.
    assert len(rows) == 3
    assert find(rows, "1510")["credit_amount"] == Decimal("1000.4")
    ore = find(rows, "3740")
    assert (ore["debit_amount"], ore["credit_amount"]) == (Decimal("0.4"), 0)
    assert find(rows, "1930")["debit_amount"] == 1000
    assert_balanced(rows)

    inv = await one(session, "SELECT status, paid_amount, remaining_amount, paid_at FROM invoices WHERE id = :id", id=invoice_id)
    assert inv["status"] == "paid"
    assert inv["paid_amount"] == Decimal("1000.4")
    assert inv["remaining_amount"] == 0
    assert inv["paid_at"] is not None

    # The payment row records the FULL remaining (planInvoicePayment's convention), not the bank allocation.
    assert (await one(session, "SELECT amount FROM invoice_payments WHERE invoice_id = :id", id=invoice_id))["amount"] == Decimal("1000.4")

  async def test_customer_invoice_over_paid_by_ore_is_accepted_with_cr_3740(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    invoice_id = await insert_customer_invoice(session, s, await insert_customer(session, s), "1000.6")
    tx_id = await insert_bank_transaction(session, s, 1001)

    result = await call(session, s.user_id, s.company_id, tx_id, [customer(invoice_id, 1001)])
    assert result["ok"] is True
    assert result["allocations"][0]["status"] == "paid"

    rows = await fetch_lines(session, result["journal_entry_id"])
    # Cr 1510 1000.60, Cr 3740 0.40 (vinst), Dr 1930 1001.
    assert len(rows) == 3
    assert find(rows, "1510")["credit_amount"] == Decimal("1000.6")
    ore = find(rows, "3740")
    assert (ore["credit_amount"], ore["debit_amount"]) == (Decimal("0.4"), 0)
    assert find(rows, "1930")["debit_amount"] == 1001
    assert_balanced(rows)

    inv = await one(session, "SELECT status, paid_amount FROM invoices WHERE id = :id", id=invoice_id)
    assert inv["status"] == "paid"
    assert inv["paid_amount"] == Decimal("1000.6")

  async def test_supplier_invoice_paid_ore_short_settles_to_paid_with_cr_3740_mirror_polarity(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), "2000.3")
    tx_id = await insert_bank_transaction(session, s, -2000)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 2000)])
    assert result["ok"] is True
    assert result["allocations"][0]["status"] == "paid"

    rows = await fetch_lines(session, result["journal_entry_id"])
    # Dr 2440 2000.30 (full remaining), Cr 3740 0.30 (vinst: paid less than owed), Cr 1930 2000.
    assert len(rows) == 3
    assert find(rows, "2440")["debit_amount"] == Decimal("2000.3")
    ore = find(rows, "3740")
    assert (ore["credit_amount"], ore["debit_amount"]) == (Decimal("0.3"), 0)
    assert find(rows, "1930")["credit_amount"] == 2000
    assert_balanced(rows)

    inv = await one(session, "SELECT status, paid_amount, remaining_amount FROM supplier_invoices WHERE id = :id", id=si)
    assert inv["status"] == "paid"
    assert inv["paid_amount"] == Decimal("2000.3")
    assert inv["remaining_amount"] == 0

  async def test_supplier_invoice_over_paid_by_ore_gets_dr_3740_forlust(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), "1999.6")
    tx_id = await insert_bank_transaction(session, s, -2000)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 2000)])
    assert result["ok"] is True
    assert result["allocations"][0]["status"] == "paid"

    rows = await fetch_lines(session, result["journal_entry_id"])
    assert len(rows) == 3
    assert find(rows, "2440")["debit_amount"] == Decimal("1999.6")
    ore = find(rows, "3740")
    assert (ore["debit_amount"], ore["credit_amount"]) == (Decimal("0.4"), 0)
    assert_balanced(rows)

  async def test_a_shortfall_of_exactly_1_kr_stays_a_real_partial_no_3740(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    si = await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1000)
    tx_id = await insert_bank_transaction(session, s, -999)

    result = await call(session, s.user_id, s.company_id, tx_id, [supplier(si, 999)])
    assert result["ok"] is True
    assert result["allocations"][0]["status"] == "partially_paid"

    rows = await fetch_lines(session, result["journal_entry_id"])
    assert len(rows) == 2
    assert not any(r["account_number"] == "3740" for r in rows)
    assert find(rows, "2440")["debit_amount"] == 999

    inv = await one(session, "SELECT status, paid_amount, remaining_amount FROM supplier_invoices WHERE id = :id", id=si)
    assert inv["status"] == "partially_paid"
    assert inv["paid_amount"] == 999
    assert inv["remaining_amount"] == 1

  async def test_samlingsbetalning_whole_krona_clump_over_two_ore_bearing_invoices_settles_both(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    customer_id = await insert_customer(session, s)
    # 500.25 + 499.75 = 1000.00 owed; a 1000 kr payment split 500/500 is 0.25 short on one and 0.25 over on the other.
    inv1 = await insert_customer_invoice(session, s, customer_id, "500.25")
    inv2 = await insert_customer_invoice(session, s, customer_id, "499.75")
    tx_id = await insert_bank_transaction(session, s, 1000)

    result = await call(session, s.user_id, s.company_id, tx_id, [customer(inv1, 500), customer(inv2, 500)])
    assert result["ok"] is True
    assert len(result["allocations"]) == 2
    for alloc in result["allocations"]:
      assert alloc["status"] == "paid"
      assert alloc["remaining_amount"] == 0

    rows = await fetch_lines(session, result["journal_entry_id"])
    # 2 x Cr 1510 (full remainings) + Dr 3740 0.25 + Cr 3740 0.25 + Dr 1930 1000.
    assert len(rows) == 5
    assert sum(r["credit_amount"] for r in rows if r["account_number"] == "1510") == 1000
    assert len([r for r in rows if r["account_number"] == "3740"]) == 2
    assert_balanced(rows)

    statuses = (await session.execute(text("SELECT status FROM invoices WHERE id IN (:a, :b)"), {"a": inv1, "b": inv2})).scalars().all()
    assert all(status == "paid" for status in statuses)


class TestAtMaxBankRowSplit:
  """crm#1297: Skatteverket pays a day's beslut in one transfer, so one bank row settles up to MAX_BANK_ROW_SPLIT
  invoices, and the verifikat still fits one read of MAX_ROWS_PER_REQUEST lines. Every invoice is half a krona short, the
  most lines an allocation books: Cr 1510 for the remaining plus Dr 3740 for the öre. Accounted also held the whole RPC
  under PostgREST's 8 s statement_timeout; here the door is many statements, so the timeout holds for each."""

  async def test_books_a_full_batch_as_one_readable_verifikat(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    customer_id = await insert_customer(session, s)
    invoices = (
      await session.execute(
        text("""
          INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal,
                                vat_amount, total, paid_amount, remaining_amount, vat_treatment)
          SELECT gen_random_uuid(), :u, :c, :customer, 'R-' || g, '2026-06-01', '2026-07-01', 'sent', 'SEK', amount.total, 0, amount.total, 0,
                 amount.total, 'standard_25'
            FROM generate_series(1, CAST(:n AS int)) AS g, LATERAL (SELECT 300.50 + g % 7 AS total) AS amount
          RETURNING id, total
        """),
        {"u": s.user_id, "c": s.company_id, "customer": customer_id, "n": MAX_BANK_ROW_SPLIT},
      )
    ).all()
    owed = sum((row.total for row in invoices), Decimal(0))
    allocations = [customer(row.id, row.total - Decimal("0.5")) for row in invoices]
    transfer = sum((a["amount"] for a in allocations), Decimal(0))
    tx_id = await insert_bank_transaction(session, s, transfer)
    await session.execute(text("SET LOCAL statement_timeout = '8s'"))

    result = await call(session, s.user_id, s.company_id, tx_id, allocations)

    assert result["ok"] is True
    assert len(result["allocations"]) == MAX_BANK_ROW_SPLIT
    assert (result["total_allocated"], result["leftover"]) == (transfer, 0)
    lines = (
      await session.execute(
        text("""
          SELECT account_number, count(*) AS n, sum(debit_amount) AS debit, sum(credit_amount) AS credit
            FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid) GROUP BY account_number ORDER BY account_number
        """),
        {"je": result["journal_entry_id"]},
      )
    ).all()
    assert [tuple(row) for row in lines] == [
      ("1510", MAX_BANK_ROW_SPLIT, 0, owed),
      ("1930", 1, transfer, 0),
      ("3740", MAX_BANK_ROW_SPLIT, MAX_BANK_ROW_SPLIT * Decimal("0.5"), 0),
    ]
    assert sum(row.n for row in lines) <= MAX_ROWS_PER_REQUEST
    settled = await one(
      session,
      """SELECT (SELECT count(*) FROM invoice_payments WHERE transaction_id = :tx) AS payments,
                (SELECT count(*) FROM invoices WHERE company_id = :c AND status <> 'paid') AS open""",
      tx=tx_id,
      c=s.company_id,
    )
    assert (settled["payments"], settled["open"]) == (MAX_BANK_ROW_SPLIT, 0)
