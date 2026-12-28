"""Rows the ledger read suites share (test_*_pg.py): verifikat stored in a given state, booked bank rows and supplier invoices, all
with the triggers on."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_lines, insert_posted_bank_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Amount = Decimal | int | str


def debit(account: str, amount: Amount) -> Line:
  return Line(account, debit_amount=amount)


def credit(account: str, amount: Amount) -> Line:
  return Line(account, credit_amount=amount)


async def insert_stored_entry(
  session: AsyncSession,
  seeded: Seeded,
  voucher_number: int,
  entry_date: date,
  *lines: Line,
  status: str = "posted",
  source_type: str = "manual",
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
) -> UUID:
  """A verifikat inserted in the status given, past commit_entry's numbering: enough for a read that only adds lines up."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status,
         reverses_id, correction_of_id)
      VALUES (:id, :u, :c, :fp, :number, 'A', :entry_date, 'Ledger read test', :source_type, :status, :reverses_id, :correction_of_id)
    """),
    {
      "id": entry_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "fp": seeded.fiscal_period_id,
      "number": voucher_number,
      "entry_date": entry_date,
      "source_type": source_type,
      "status": status,
      "reverses_id": reverses_id,
      "correction_of_id": correction_of_id,
    },
  )
  await insert_lines(session, entry_id, lines)
  await commit_checks(session)
  return entry_id


async def insert_bank_row(session: AsyncSession, seeded: Seeded, transaction_date: date, **columns: Any) -> UUID:
  """A bank row: 500 kr out unless `columns` says otherwise."""
  row = {
    "id": uuid4(),
    "company_id": seeded.company_id,
    "user_id": seeded.user_id,
    "currency": "SEK",
    "amount": -500,
    "date": transaction_date,
    "description": f"Payment {columns.get('merchant_name')}",
    **columns,
  }
  await session.execute(text(f"INSERT INTO transactions ({', '.join(row)}) VALUES ({', '.join(f':{name}' for name in row)})"), row)
  return row["id"]


async def book_bank_row(session: AsyncSession, seeded: Seeded, transaction_id: UUID, voucher_number: int, lines: Sequence[Line], **entry: Any) -> UUID:
  """The bank row's posted verifikat, and the row pointing at it."""
  entry_id = await insert_posted_bank_journal_entry(session, seeded, transaction_id=transaction_id, voucher_number=voucher_number, lines=lines, **entry)
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"e": entry_id, "t": transaction_id})
  await commit_checks(session)
  return entry_id


async def insert_supplier(session: AsyncSession, seeded: Seeded, name: str) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, :name)"),
    {"id": supplier_id, "u": seeded.user_id, "c": seeded.company_id, "name": name},
  )
  return supplier_id


async def insert_supplier_invoice(
  session: AsyncSession,
  seeded: Seeded,
  supplier_id: UUID,
  arrival_number: int,
  invoice_date: date,
  items: Sequence[tuple[str, Amount]],
  **columns: Any,
) -> None:
  """A supplier invoice and its rows, (account, line_total): 1 000 kr and 25 % moms unless `columns` says otherwise."""
  row = {
    "id": uuid4(),
    "user_id": seeded.user_id,
    "company_id": seeded.company_id,
    "supplier_id": supplier_id,
    "arrival_number": arrival_number,
    "supplier_invoice_number": f"SI-{arrival_number}",
    "invoice_date": invoice_date,
    "due_date": invoice_date,
    "status": "registered",
    "vat_treatment": "standard_25",
    "is_credit_note": False,
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    **columns,
  }
  await session.execute(text(f"INSERT INTO supplier_invoices ({', '.join(row)}) VALUES ({', '.join(f':{name}' for name in row)})"), row)
  for account, amount in items:
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items (supplier_invoice_id, description, quantity, unit_price, line_total, account_number, vat_rate, vat_amount)
        VALUES (:invoice, 'Line', 1, :amount, :amount, :account, 0, 0)
      """),
      {"invoice": row["id"], "amount": Decimal(amount), "account": account},
    )
