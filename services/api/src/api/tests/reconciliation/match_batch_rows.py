"""Rows the match_batch_allocate pg cases seed (the helpers of tests/pg/match-batch-allocate*.pg.test.ts), written
through the test's session as Accounted's superuser pool wrote them."""

import itertools
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_arrival = itertools.count(1)


async def seed_tenant(session: AsyncSession, *, is_closed: bool = False) -> Seeded:
  """seedTenant: a user, their company (owner) and an open 2026 fiscal period."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id, is_closed=is_closed))


async def insert_supplier(session: AsyncSession, s: Seeded, name: str = "Leverantör AB") -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, :name, 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id, "name": name},
  )
  return supplier_id


async def insert_supplier_invoice(
  session: AsyncSession, s: Seeded, supplier_id: UUID, total: Decimal | int | str, *, status: str = "approved", number: str | None = None
) -> UUID:
  invoice_id = uuid4()
  arrival = next(_arrival)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date, status,
         currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :s, :arrival, :number, '2026-06-01', '2026-07-01', '2026-06-01', :status, 'SEK',
              :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "s": supplier_id,
      "arrival": arrival,
      "number": number or f"LF-{arrival}",
      "status": status,
      "total": Decimal(str(total)),
    },
  )
  return invoice_id


async def insert_customer(session: AsyncSession, s: Seeded, name: str = "Kund AB") -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO customers (id, user_id, company_id, name, customer_type, country)
      VALUES (:id, :u, :c, :name, 'swedish_business', 'SE')
    """),
    {"id": customer_id, "u": s.user_id, "c": s.company_id, "name": name},
  )
  return customer_id


async def insert_customer_invoice(
  session: AsyncSession, s: Seeded, customer_id: UUID, total: Decimal | int | str, *, status: str = "sent", number: str | None = None
) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
         paid_amount, remaining_amount, vat_treatment)
      VALUES (:id, :u, :c, :customer, :number, '2026-06-01', '2026-07-01', :status, 'SEK', :total, 0, :total, 0, :total, 'standard_25')
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "customer": customer_id,
      "number": number or f"F-{str(invoice_id)[:8]}",
      "status": status,
      "total": Decimal(str(total)),
    },
  )
  return invoice_id


async def insert_bank_transaction(
  session: AsyncSession,
  s: Seeded,
  amount: Decimal | int | str,
  *,
  date: str = "2026-06-05",
  currency: str = "SEK",
  description: str = "Bank transfer",
  cash_account_id: UUID | None = None,
) -> UUID:
  """insertTransaction: an uncategorized bank row."""
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category, cash_account_id)
      VALUES (:id, :u, :c, CAST(CAST(:d AS text) AS date), :description, :amount, :currency, 'uncategorized', :cash)
    """),
    {
      "id": tx_id,
      "u": s.user_id,
      "c": s.company_id,
      "d": date,
      "description": description,
      "amount": Decimal(str(amount)),
      "currency": currency,
      "cash": cash_account_id,
    },
  )
  return tx_id


async def fetch_lines(session: AsyncSession, journal_entry_id: Any) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines
       WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY sort_order
    """),
    {"je": str(journal_entry_id)},
  )
  return [dict(r) for r in rows.mappings().all()]


def line_shapes(lines: Iterable[Mapping[str, Any]]) -> list[str]:
  """`1930 D8500 K0` per line, the amounts as JS prints them."""

  def num(value: Any) -> str:
    return f"{Decimal(str(value)).normalize():f}"

  return [f"{line['account_number']} D{num(line['debit_amount'])} K{num(line['credit_amount'])}" for line in lines]


async def one(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any]:
  row = (await session.execute(text(sql), params)).mappings().one()
  return dict(row)
