"""Port of tests/pg/match-batch-allocate-cash-lines.pg.test.ts (20261031100700, crm#1539): a kontantmetoden company's bank
row that pays several customer invoices with no verifikat yet books each invoice's sale in the samlingsverifikat from
cash_lines (api.invoices.batch_cash_method_guard), never a 1510 clearing.

- The ticket's case: two RUT invoices (customer shares 500,00 and 562,50), one row of 1 063, the second paid 0,50 over:
  revenue + moms per invoice, 0,50 on 3740, one bank leg, source_type invoice_cash_payment, both invoices paid.
- An unbooked invoice without lines is refused (BATCH_CASH_METHOD_UNBOOKED_INVOICE), as the application refuses it.
- Lines that do not net to the allocation, lines for an accrual company, an unknown account and a key outside the batch
  are refused, with nothing written.
"""

from collections import defaultdict
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.reconciliation.service import match_batch_allocate
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, scalar
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import fetch_lines, insert_bank_transaction, insert_customer, one, seed_tenant
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]

D = Decimal


async def tenant_on(session: AsyncSession, method: str) -> Seeded:
  s = await seed_tenant(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, :method)"),
    {"u": s.user_id, "c": s.company_id, "method": method},
  )
  await seed_chart_of_accounts(session, s.company_id, "aktiebolag")
  # The application seeds 3740 the first time it is needed; the RPC requires it active.
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, plan_type, is_system_account)
      VALUES (:u, :c, '3740', 'Öres- och kronutjämning', 3, '37', 'revenue', 'credit', 'full_bas', false)
      ON CONFLICT DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  return s


async def rut_invoice(session: AsyncSession, s: Seeded, labour: int, vat: int, deduction: Decimal | int) -> UUID:
  """An unbooked RUT invoice: labour + 25 % moms, the customer owes total - deduction."""
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
         deduction_total, paid_amount, remaining_amount, vat_treatment)
      VALUES (:id, :u, :c, :customer, :number, '2026-10-01', '2026-10-31', 'sent', 'SEK', :labour, :vat, :total, :deduction, 0, :remaining,
              'standard_25')
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "customer": await insert_customer(session, s),
      "number": f"F-{str(invoice_id)[:8]}",
      "labour": labour,
      "vat": vat,
      "total": labour + vat,
      "deduction": deduction,
      "remaining": labour + vat - deduction,
    },
  )
  return invoice_id


async def income(session: AsyncSession, s: Seeded, amount: int) -> UUID:
  return await insert_bank_transaction(session, s, amount, date="2026-10-28", description="Bankgiro")


async def call(session: AsyncSession, s: Seeded, tx_id: UUID, allocations: list[tuple[UUID, int]], cash_lines: Any) -> dict[str, Any]:
  rows = [{"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": amount} for invoice_id, amount in allocations]
  async with as_user(session, s.user_id, s.company_id):
    return await match_batch_allocate(session, tx_id, rows, s.company_id, cash_lines=cash_lines)


def line(account: str, *, debit: Any = 0, credit: Any = 0, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


class TestCashLinesKontantmetoden:
  async def test_books_two_unbooked_rut_invoices_and_the_0_50_overpayment_in_one_samlingsverifikat(self, session: AsyncSession) -> None:
    s = await tenant_on(session, "cash")
    a = await rut_invoice(session, s, 800, 200, 500)
    b = await rut_invoice(session, s, 900, 225, D("562.5"))
    tx_id = await income(session, s, 1063)

    result = await call(
      session,
      s,
      tx_id,
      [(a, 500), (b, 563)],
      {
        str(a): [line("3001", credit=400, line_description="Försäljning A"), line("2611", credit=100)],
        str(b): [line("3001", credit=450), line("2611", credit=D("112.5")), line("3740", credit=D("0.5"))],
      },
    )
    assert (result["ok"], result["cash_method"]) == (True, True)
    await commit_checks(session)

    entry_id = result["journal_entry_id"]
    entry = await one(session, "SELECT source_type, status FROM journal_entries WHERE id = CAST(:id AS uuid)", id=entry_id)
    assert entry == {"source_type": "invoice_cash_payment", "status": "posted"}

    net: dict[str, Decimal] = defaultdict(Decimal)
    for posted in await fetch_lines(session, entry_id):
      net[posted["account_number"]] += posted["credit_amount"] - posted["debit_amount"]
    # Neither 1510 nor 1513.
    assert net == {"3001": 850, "2611": D("212.5"), "3740": D("0.5"), "1930": -1063}

    settled = "SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :id"
    first = await one(session, settled, id=a)
    assert (first["status"], first["paid_amount"]) == ("paid", 500)
    assert await one(session, settled, id=b) == {"status": "paid", "paid_amount": D("562.5"), "remaining_amount": 0}

    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE journal_entry_id = CAST(:id AS uuid)", id=entry_id) == 2
    assert str(await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx_id)) == entry_id

  async def test_refuses_an_unbooked_invoice_of_a_kontantmetoden_company_without_lines(self, session: AsyncSession) -> None:
    s = await tenant_on(session, "cash")
    a = await rut_invoice(session, s, 800, 200, 500)
    result = await call(session, s, await income(session, s, 500), [(a, 500)], None)
    assert (result["ok"], result["code"]) == (False, "BATCH_CASH_METHOD_UNBOOKED_INVOICE")

  async def test_refuses_lines_that_do_not_net_for_an_accrual_company_on_an_unknown_account_or_outside_the_batch(self, session: AsyncSession) -> None:
    cash = await tenant_on(session, "cash")
    a = await rut_invoice(session, cash, 800, 200, 500)
    tx_id = await income(session, cash, 500)

    for lines, reason in (
      ([line("3001", credit=600)], "unbalanced"),
      ([line("3001", debit=1, credit=636)], "amount"),
      ([line("3999", credit=500)], "account"),
    ):
      result = await call(session, cash, tx_id, [(a, 500)], {str(a): lines})
      assert (result["ok"], result["code"], result["details"]["reason"]) == (False, "BATCH_CASH_LINES_INVALID", reason)

    extra_key = await call(session, cash, tx_id, [(a, 500)], {str(a): [line("3001", credit=500)], str(uuid4()): [line("3001", credit=1)]})
    assert (extra_key["ok"], extra_key["code"]) == (False, "BATCH_CASH_LINES_MIXED")
    assert await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx_id) is None

    accrual = await tenant_on(session, "accrual")
    c = await rut_invoice(session, accrual, 800, 200, 500)
    result = await call(session, accrual, await income(session, accrual, 500), [(c, 500)], {str(c): [line("3001", credit=500)]})
    assert (result["ok"], result["code"]) == (False, "BATCH_CASH_LINES_INVALID")
    assert result["details"]["reason"] == "not_an_unbooked_cash_invoice_paid_in_full"
