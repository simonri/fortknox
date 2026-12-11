"""The bank row shapes the bank-row anchor and open-read tests run through the database and through every door: each
shape states what the one answer is. The port of Accounted's tests/pg/bank-row-shapes.ts.

Accounted's `Books` carried a supabase-js client over postgrest-over-pg for the doors; Fortknox's doors take the
test's session, so `Books` carries none. Every row lives in the test's transaction (see fixtures/pg.py).
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_cash_account,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_lines,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  post,
  set_active_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class Books:
  user_id: UUID
  company_id: UUID
  period: UUID
  cash: UUID

  @property
  def seeded(self) -> Seeded:
    return Seeded(self.user_id, self.company_id, self.period)


DATE = date(2026, 3, 10)

AMOUNT = 1250


async def books(session: AsyncSession) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await set_active_company(session, user_id, company_id)
  period = await insert_fiscal_period(session, user_id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")
  cash = await insert_cash_account(session, company_id, "1930", currency="SEK")
  # Accounted's insertCashAccount took isPrimary; the shared Fortknox inserter writes false.
  await session.execute(text("UPDATE cash_accounts SET is_primary = true WHERE id = :id"), {"id": cash})
  return Books(user_id, company_id, period, cash)


def bank_lines(amount: Decimal | int, account: str = "1930") -> tuple[Line, Line]:
  if amount >= 0:
    return (Line(account, debit_amount=amount, credit_amount=0), Line("3001", debit_amount=0, credit_amount=amount))
  return (Line(account, debit_amount=0, credit_amount=-amount), Line("6110", debit_amount=-amount, credit_amount=0))


async def entry(session: AsyncSession, b: Books, amount: Decimal | int, **extra: Any) -> UUID:
  params: dict[str, Any] = {"voucher_number": 0, "entry_date": DATE, "lines": bank_lines(amount), **extra}
  return await insert_posted_journal_entry(session, b.seeded, **params)


async def correction_of(
  session: AsyncSession,
  b: Books,
  original: UUID,
  amount: Decimal | int,
  account: str = "1930",
  lines: tuple[Line, ...] | None = None,
) -> UUID:
  """A posted correction (correction_of_id) of `original`: draft, lines, post."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
         entry_date, description, source_type, status, correction_of_id)
      VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Rättelse', 'correction', 'draft', :original)
    """),
    {"id": entry_id, "u": b.user_id, "c": b.company_id, "fp": b.period, "d": DATE, "original": original},
  )
  await insert_lines(session, entry_id, lines if lines is not None else bank_lines(amount, account))
  await post(session, entry_id)
  return entry_id


async def reverse(session: AsyncSession, entry_id: UUID) -> None:
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})


async def link(session: AsyncSession, b: Books, tx_id: UUID, entry_id: UUID, amount: Decimal | int, role: str = "bank_line") -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, :e, :amount, :role)
    """),
    {"id": uuid4(), "u": b.user_id, "c": b.company_id, "t": tx_id, "e": entry_id, "amount": amount, "role": role},
  )


async def set_pointer(session: AsyncSession, tx_id: UUID, entry_id: UUID) -> None:
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e, is_business = true WHERE id = :t"), {"t": tx_id, "e": entry_id})


async def payment(session: AsyncSession, b: Books, tx_id: UUID, entry_id: UUID | None, amount: Decimal | int) -> None:
  """A payment row on the bank row: of a posted verifikat, or of one that was deleted (the FK nulled it)."""
  customer = uuid4()
  invoice = uuid4()
  await session.execute(text("ALTER TABLE invoice_payments DISABLE TRIGGER USER"))
  await session.execute(text("ALTER TABLE invoices DISABLE TRIGGER USER"))
  try:
    await session.execute(
      text("INSERT INTO customers (id, user_id, company_id, name, customer_type, country) VALUES (:id, :u, :c, 'K', 'swedish_business', 'SE')"),
      {"id": customer, "u": b.user_id, "c": b.company_id},
    )
    await session.execute(
      text("""
        INSERT INTO invoices
          (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
           paid_amount, remaining_amount)
        VALUES (:id, :u, :c, :customer, :number, '2026-03-01', '2026-03-31', 'paid', 'SEK', :amount, 0, :amount, :amount, 0)
      """),
      {"id": invoice, "u": b.user_id, "c": b.company_id, "customer": customer, "number": f"F-{str(invoice)[:6]}", "amount": abs(amount)},
    )
    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id)
        VALUES (:u, :c, :invoice, :d, :amount, 'SEK', :e, :t)
      """),
      {"u": b.user_id, "c": b.company_id, "invoice": invoice, "d": DATE, "amount": abs(amount), "e": entry_id, "t": tx_id},
    )
  finally:
    await session.execute(text("ALTER TABLE invoice_payments ENABLE TRIGGER USER"))
    await session.execute(text("ALTER TABLE invoices ENABLE TRIGGER USER"))


Shape = Literal[
  "free",
  "own_pointer",
  "reconciled_pointer",
  "stale_pointer",
  "corrected",
  "corrected_twice",
  "correction_reversed",
  "correction_left_the_bank",
  "link_posted",
  "link_reversed",
  "link_corrected",
  "other_link_only",
  "payment_posted",
  "payment_reversed",
  "payment_corrected",
  "payment_verifikat_gone",
  "ignored",
  "private",
]


async def _bank_chart(session: AsyncSession, b: Books) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '1931', 'Bank', 1, 'asset', 'debit') ON CONFLICT DO NOTHING
    """),
    {"u": b.user_id, "c": b.company_id},
  )


async def row(session: AsyncSession, b: Books, shape: Shape, amount: Decimal | int) -> UUID:
  tx = await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=amount, cash_account_id=b.cash, description="Inbetalning")
  if shape == "ignored":
    # Accounted's insertTransaction took isIgnored; the shared Fortknox inserter writes false.
    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :id"), {"id": tx})
  if shape == "private":
    await session.execute(text("UPDATE transactions SET is_business = false WHERE id = :id"), {"id": tx})
  if shape == "own_pointer":
    own = await insert_posted_bank_journal_entry(session, b.seeded, transaction_id=tx, voucher_number=0, entry_date=DATE, lines=bank_lines(amount))
    await set_pointer(session, tx, own)
  if shape == "reconciled_pointer":
    await set_pointer(session, tx, await entry(session, b, amount))
    await session.execute(text("UPDATE transactions SET reconciliation_method = 'manual' WHERE id = :id"), {"id": tx})
  if shape in ("stale_pointer", "corrected", "corrected_twice", "correction_reversed"):
    original = await entry(session, b, amount)
    await set_pointer(session, tx, original)
    if shape != "stale_pointer":
      await _bank_chart(session, b)
      # The prod shape: the correction took the bank leg to another bank account.
      first = await correction_of(session, b, original, amount, "1931")
      await reverse(session, original)
      if shape in ("corrected_twice", "correction_reversed"):
        await reverse(session, first)
      if shape == "corrected_twice":
        await correction_of(session, b, first, amount, "1931")
    else:
      await reverse(session, original)
  if shape == "correction_left_the_bank":
    original = await entry(session, b, amount)
    await set_pointer(session, tx, original)
    # crm#1433: a purchase rebooked as a supplier invoice takes the money off the bank.
    await correction_of(
      session,
      b,
      original,
      amount,
      "1930",
      (Line("6110", debit_amount=abs(amount), credit_amount=0), Line("2999", debit_amount=0, credit_amount=abs(amount))),
    )
    await reverse(session, original)
  if shape == "link_posted":
    await link(session, b, tx, await entry(session, b, amount), amount)
  if shape == "link_reversed":
    e = await entry(session, b, amount)
    await link(session, b, tx, e, amount)
    await reverse(session, e)
  if shape == "link_corrected":
    # A failed relink: correctEntry logs it and the link stays behind.
    e = await entry(session, b, amount)
    await link(session, b, tx, e, amount)
    await correction_of(session, b, e, amount)
    await reverse(session, e)
  if shape == "other_link_only":
    other = 10 if amount > 0 else -10
    await link(session, b, tx, await entry(session, b, other), other, "other")
  if shape == "payment_posted":
    await payment(session, b, tx, await entry(session, b, amount), amount)
  if shape in ("payment_reversed", "payment_corrected"):
    e = await entry(session, b, amount)
    await payment(session, b, tx, e, amount)
    if shape == "payment_corrected":
      await correction_of(session, b, e, amount)
    await reverse(session, e)
  if shape == "payment_verifikat_gone":
    await payment(session, b, tx, None, amount)
  return tx


@dataclass(frozen=True, slots=True)
class Expected:
  booked: bool
  """public.is_transaction_booked, the computed column and the anchor view."""
  open: bool
  """The rows the work lists show: open work."""
  gate: str | None = None
  """decideBankRowRebooking without replace; None: the gate does not read this shape (no writer makes it)."""


SHAPES: dict[Shape, Expected] = {
  "free": Expected(booked=False, open=True, gate="open"),
  "own_pointer": Expected(booked=True, open=False, gate="refuse:pointer"),
  "reconciled_pointer": Expected(booked=True, open=False, gate="refuse:reconciliation"),
  "stale_pointer": Expected(booked=False, open=True, gate="open"),
  "corrected": Expected(booked=True, open=False, gate="refuse:link"),
  "corrected_twice": Expected(booked=True, open=False, gate="refuse:link"),
  "correction_reversed": Expected(booked=False, open=True, gate="open"),
  "correction_left_the_bank": Expected(booked=False, open=True, gate="open"),
  "link_posted": Expected(booked=True, open=False, gate="refuse:link"),
  "link_reversed": Expected(booked=False, open=True, gate="open"),
  "link_corrected": Expected(booked=True, open=False, gate="refuse:link"),
  "other_link_only": Expected(booked=False, open=True, gate="open"),
  "payment_posted": Expected(booked=True, open=False),
  "payment_reversed": Expected(booked=False, open=True),
  "payment_corrected": Expected(booked=True, open=False),
  "payment_verifikat_gone": Expected(booked=False, open=True, gate="open"),
  "ignored": Expected(booked=False, open=False, gate="refuse:ignored"),
  "private": Expected(booked=False, open=False, gate="open"),
}
