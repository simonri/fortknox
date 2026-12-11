"""Port of tests/pg/cash-partial-installments.pg.test.ts: kontantmetoden partial payments (buildInvoiceCashPartialLines).

The builder is pure, so its own suite pins the arithmetic. What only a real Postgres can pin is that the installments
it produces survive the ledger:

1. every installment passes the posting guards (balance, period) as one invoice_cash_payment verifikat each, several
   per invoice;
2. the AR sub-ledger takes one transaction-less row per installment and the rows add up to the invoice;
3. get_vat_declaration_totals reports each installment's moms in the month it was received (bokslutsmetoden), and
   over the year exactly the invoice's moms per rate and its revenue per account.

needs_stub: the builder (api.bookkeeping.invoice_cash_partial_lines, bookkeeping.delta.21) and the
get_vat_declaration_totals RPC (api.vat.service, vat) are not ported yet.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.invoice_cash_partial_lines import build_invoice_cash_partial_lines
from api.money import round_ore
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_posted_journal_entry, seed_company
from api.vat.service import get_vat_declaration_totals
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REVENUE_AND_VAT = ["3001", "3002", "3003", "2611", "2621", "2631"]
NET_ACCOUNTS = ["2650", "1650"]


def item(item_id: str, net: Decimal, rate: int, vat: Decimal) -> dict[str, Any]:
  return {
    "id": item_id,
    "invoice_id": "inv",
    "description": f"Rad {item_id}",
    "quantity": 1,
    "unit": "st",
    "unit_price": net,
    "line_total": net,
    "vat_rate": rate,
    "vat_amount": vat,
    "sort_order": 0,
    "created_at": "2026-02-01",
  }


async def seed_cash_invoice(session: AsyncSession, seeded: Seeded) -> dict[str, Any]:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Delbetalare AB', 'swedish_business')"),
    {"id": customer_id, "u": seeded.user_id, "c": seeded.company_id},
  )
  invoice_id = uuid4()
  # 25 %: 1 000 + 250; 12 %: 500 + 60; 6 %: 199,99 + 12 = 2 021,99.
  invoice = {
    "id": invoice_id,
    "invoice_number": f"F-{str(invoice_id)[:8]}",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "subtotal": Decimal("1699.99"),
    "vat_amount": Decimal("322"),
    "total": Decimal("2021.99"),
    "deduction_total": 0,
    "items": [
      item("a", Decimal("1000"), 25, Decimal("250")),
      item("b", Decimal("500"), 12, Decimal("60")),
      item("c", Decimal("199.99"), 6, Decimal("12")),
    ],
  }
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, subtotal, vat_amount, total, vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, '2026-02-15', '2026-03-15', 'SEK',
              :subtotal, :vat, :total, 'standard_25', 25, 'sent', 0, :total)
    """),
    {
      "id": invoice_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "customer": customer_id,
      "number": invoice["invoice_number"],
      "subtotal": invoice["subtotal"],
      "vat": invoice["vat_amount"],
      "total": invoice["total"],
    },
  )
  return invoice


async def vat_totals(session: AsyncSession, company_id: UUID, start: date, end: date) -> dict[str, Decimal]:
  payload = await get_vat_declaration_totals(session, company_id, start, end, [*REVENUE_AND_VAT, *NET_ACCOUNTS], REVENUE_AND_VAT, NET_ACCOUNTS)
  return {t["account_number"]: round_ore(Decimal(str(t["credit"])) - Decimal(str(t["debit"]))) for t in payload["totals"]}


class TestKontantmetodenInstallmentsInTheLedger:
  @pytest.mark.needs_stub("api.bookkeeping.invoice_cash_partial_lines.build_invoice_cash_partial_lines")
  async def test_books_each_installment_in_its_own_month_and_the_year_adds_up_to_the_invoice(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    invoice = await seed_cash_invoice(session, seeded)
    installments = [(date(2026, 3, 10), Decimal("700")), (date(2026, 4, 20), Decimal("1000")), (date(2026, 6, 5), Decimal("321.99"))]

    paid: Any = Decimal(0)
    booked: list[dict[str, Decimal]] = []
    for index, (installment_date, amount) in enumerate(installments):
      result = build_invoice_cash_partial_lines(invoice, "aktiebolag", {"prior_paid": paid, "amount": amount}, "Delbetalare AB", "1930")
      if not result["ok"]:
        raise AssertionError(result["reason"])
      entry_id = await insert_posted_journal_entry(
        session,
        seeded,
        voucher_number=100 + index,
        entry_date=installment_date,
        description=result["description"],
        source_type="invoice_cash_payment",
        source_id=invoice["id"],
        lines=[
          Line(line["account_number"], debit_amount=line["debit_amount"], credit_amount=line["credit_amount"], dimensions=line.get("dimensions") or {})
          for line in result["lines"]
        ],
      )
      await commit_checks(session)
      await session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
          VALUES (:u, :c, :i, :d, :amount, 'SEK', :e)
        """),
        {"u": seeded.user_id, "c": seeded.company_id, "i": invoice["id"], "d": installment_date, "amount": amount, "e": entry_id},
      )
      booked.append(
        {
          line["account_number"]: round_ore(Decimal(str(line["credit_amount"])) - Decimal(str(line["debit_amount"])))
          for line in result["lines"]
          if line["account_number"] != "1930"
        }
      )
      paid = result["paid_after"]
    assert Decimal(str(paid)) == Decimal("2021.99")

    # 1 + 2: three posted verifikat on the invoice, three sub-ledger rows.
    entries = (
      await session.execute(
        text("""SELECT count(*) FROM journal_entries
                 WHERE company_id = :c AND source_type = 'invoice_cash_payment' AND source_id = :i AND status = 'posted'"""),
        {"c": seeded.company_id, "i": invoice["id"]},
      )
    ).scalar_one()
    assert entries == 3
    payments = (
      await session.execute(text("SELECT count(*) AS n, sum(amount) AS total FROM invoice_payments WHERE invoice_id = :i"), {"i": invoice["id"]})
    ).one()
    assert (payments.n, payments.total) == (3, Decimal("2021.99"))

    # 3: each month reports its own installment's moms and revenue...
    assert await vat_totals(session, seeded.company_id, date(2026, 3, 1), date(2026, 3, 31)) == booked[0]
    assert await vat_totals(session, seeded.company_id, date(2026, 4, 1), date(2026, 4, 30)) == booked[1]
    assert await vat_totals(session, seeded.company_id, date(2026, 6, 1), date(2026, 6, 30)) == booked[2]
    # ...and the year exactly the invoice, per rate.
    assert await vat_totals(session, seeded.company_id, date(2026, 1, 1), date(2026, 12, 31)) == {
      "3001": Decimal("1000"),
      "2611": Decimal("250"),
      "3002": Decimal("500"),
      "2621": Decimal("60"),
      "3003": Decimal("199.99"),
      "2631": Decimal("12"),
    }
