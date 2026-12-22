"""Row builders for the reconciliation.api.02 tests: the shapes Accounted's suites queued as Supabase results, written as
real rows (foreign-currency transactions and lines, primary / IBAN-carrying cash accounts, reversed and corrected
verifikat), plus a real database error for the failure paths."""

import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, post
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class L:
  """A ledger line: debit/credit in SEK, optionally the foreign amount (currency + amount_in_currency)."""

  account_number: str
  debit_amount: Decimal | int | str = 0
  credit_amount: Decimal | int | str = 0
  currency: str = "SEK"
  amount_in_currency: Decimal | int | str | None = None


def bank_lines(amount: Decimal | int | str, account: str = "1930", other: str | None = None, **foreign: Any) -> tuple[L, L]:
  """A balanced pair moving `amount` on the bank account (+ in, - out) against `other` (3001 in, 5010 out)."""
  value = Decimal(str(amount))
  if value >= 0:
    return (L(account, debit_amount=value, **foreign), L(other or "3001", credit_amount=value))
  return (L(account, credit_amount=-value, **foreign), L(other or "5010", debit_amount=-value))


async def entry(
  session: AsyncSession,
  s: Seeded,
  number: int,
  lines: Sequence[L],
  *,
  on: date = date(2026, 6, 1),
  source_type: str = "manual",
  status: str = "posted",
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  fiscal_period_id: UUID | None = None,
  series: str = "A",
  description: str = "Test entry",
) -> UUID:
  """A verifikat with its lines, posted unless status='draft'."""
  entry_id = await insert_draft_journal_entry(
    session, s, entry_date=on, voucher_number=number, source_type=source_type, fiscal_period_id=fiscal_period_id, voucher_series=series, description=description
  )
  if reverses_id or correction_of_id:
    await session.execute(
      text("UPDATE journal_entries SET reverses_id = :r, correction_of_id = :co WHERE id = :id"), {"r": reverses_id, "co": correction_of_id, "id": entry_id}
    )
  for i, line in enumerate(lines):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
        VALUES (:je, :acct, :d, :c, :cur, :aic, :i)
      """),
      {
        "je": entry_id,
        "acct": line.account_number,
        "d": Decimal(str(line.debit_amount)),
        "c": Decimal(str(line.credit_amount)),
        "cur": line.currency,
        "aic": None if line.amount_in_currency is None else Decimal(str(line.amount_in_currency)),
        "i": i,
      },
    )
  if status != "draft":
    await post(session, entry_id)
  return entry_id


async def reverse(session: AsyncSession, s: Seeded, original: UUID, number: int, lines: Sequence[L], *, on: date = date(2026, 6, 1)) -> UUID:
  """correctEntry's storno: the mirror verifikat, the original flipped to reversed."""
  storno = await entry(session, s, number, lines, on=on, source_type="storno", reverses_id=original)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
  return storno


async def fiscal_year(session: AsyncSession, s: Seeded, year: int) -> UUID:
  return await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))


async def cash_account(
  session: AsyncSession,
  company_id: UUID,
  ledger_account: str,
  *,
  currency: str = "SEK",
  is_primary: bool = False,
  iban: str | None = None,
  enabled: bool = True,
  bank_connection_id: UUID | None = None,
  account_id: UUID | None = None,
) -> UUID:
  cash_id = account_id or uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary, enabled, source, iban, bank_connection_id)
      VALUES (:id, :c, :acct, :cur, :primary, :enabled, 'manual', :iban, :conn)
    """),
    {
      "id": cash_id,
      "c": company_id,
      "acct": ledger_account,
      "cur": currency,
      "primary": is_primary,
      "enabled": enabled,
      "iban": iban,
      "conn": bank_connection_id,
    },
  )
  return cash_id


async def transaction(
  session: AsyncSession,
  s: Seeded,
  amount: Decimal | int | str,
  on: date = date(2026, 6, 1),
  *,
  currency: str = "SEK",
  journal_entry_id: UUID | None = None,
  cash_account_id: UUID | None = None,
  is_ignored: bool = False,
  reconciliation_method: str | None = "derive",
  reference: str | None = None,
  description: str = "Test tx",
  merchant_name: str | None = None,
  transaction_id: UUID | None = None,
) -> UUID:
  tx_id = transaction_id or uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, journal_entry_id, cash_account_id,
                                is_ignored, reconciliation_method, reference, merchant_name, category)
      VALUES (:id, :c, :u, :cur, :amount, :d, :desc, :je, :cash, :ign, :method, :ref, :merchant, 'uncategorized')
    """),
    {
      "id": tx_id,
      "c": s.company_id,
      "u": s.user_id,
      "cur": currency,
      "amount": Decimal(str(amount)),
      "d": on,
      "desc": description,
      "je": journal_entry_id,
      "cash": cash_account_id,
      "ign": is_ignored,
      # "derive": 'manual' on a linked row, NULL on a free one; None writes NULL (a categorization link).
      "method": ("manual" if journal_entry_id else None) if reconciliation_method == "derive" else reconciliation_method,
      "ref": reference,
      "merchant": merchant_name,
    },
  )
  return tx_id


async def junction(session: AsyncSession, s: Seeded, transaction_id: UUID, journal_entry_id: UUID, amount: Decimal | int, role: str = "bank_line") -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:u, :c, :t, :je, :amount, :role)
    """),
    {"u": s.user_id, "c": s.company_id, "t": transaction_id, "je": journal_entry_id, "amount": Decimal(amount), "role": role},
  )


async def invoice(session: AsyncSession, s: Seeded, total: int = 1000) -> UUID:
  """A sent customer invoice (and its customer)."""
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, DATE '2026-04-01', DATE '2026-05-01', 'SEK', :total, 0, :total,
              'standard_25', 25, 'sent', 0, :total)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}", "total": total},
  )
  return invoice_id


async def supplier_invoice(session: AsyncSession, s: Seeded, total: int = 1000, *, arrival: int = 1) -> UUID:
  """An approved supplier invoice (and its supplier)."""
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment,
         reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, DATE '2026-04-01', DATE '2026-05-01', DATE '2026-04-01',
              'approved', 'SEK', :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id, "arrival": arrival, "number": f"LF-{arrival}", "total": total},
  )
  return invoice_id


async def raise_db_error(session: AsyncSession, message: str = "boom", code: str = "P0001") -> None:
  """A real database error (a DBAPIError carrying `message` and the SQLSTATE `code`), as a failed PostgREST read
  answered."""
  await session.execute(text(_raise(message, code)))


def _raise(message: str, code: str) -> str:
  return f"DO $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{code}'; END $$"


@asynccontextmanager
async def failing_statements(session: AsyncSession, pattern: str, message: str, code: str) -> AsyncIterator[None]:
  """While open, every statement whose SQL matches `pattern` fails in the database with `message` and `code` instead of
  running, whatever helper sends it."""
  connection = (await session.connection()).sync_connection
  assert connection is not None

  def fail(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _executemany: bool) -> tuple[str, Any]:
    return (_raise(message, code), ()) if re.search(pattern, statement) else (statement, parameters)

  event.listen(connection, "before_cursor_execute", fail, retval=True)
  try:
    yield
  finally:
    event.remove(connection, "before_cursor_execute", fail)


async def tx_row(session: AsyncSession, transaction_id: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("SELECT journal_entry_id, cash_account_id, reconciliation_method, is_business, potential_journal_entry_id FROM transactions WHERE id = :t"),
        {"t": transaction_id},
      )
    )
    .mappings()
    .one()
  )
  return {k: (str(v) if isinstance(v, UUID) else v) for k, v in row.items()}
