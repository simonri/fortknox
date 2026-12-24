"""Seeders shared by the ports of tests/pg/attach-supplier-invoice-settlement-voucher and
tests/pg/link-supplier-invoice-voucher-kontantmetod: a company with an accounting method, a supplier invoice, posted
payment verifikat and a posted kontantmetoden cut-off, all through the test's own session."""

import random
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.money import js_round2
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, post, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_arrival_seq = 0


def _next_arrival() -> int:
  global _arrival_seq
  _arrival_seq += 1
  return _arrival_seq


async def seed_company_with_method(session: AsyncSession, method: str | None) -> Seeded:
  """seed_company() inserts the company, its owner and the 2026 period, but no company_settings row."""
  company = await seed_company(session)
  if method is not None:
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, :m)"),
      {"u": company.user_id, "c": company.company_id, "m": method},
    )
  return company


async def seed_supplier_invoice(
  session: AsyncSession,
  company: Seeded,
  *,
  total: Decimal | int = 1000,
  status: str = "registered",
  paid_amount: Decimal | int | None = None,
  currency: str = "SEK",
  exchange_rate: Decimal | float | None = None,
  is_credit_note: bool = False,
  registration_entry_id: UUID | None = None,
  invoice_date: date = date(2026, 4, 1),
  due_date: date = date(2026, 5, 1),
  approved_at: datetime | None = None,
) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, :currency)
    """),
    {"id": supplier_id, "u": company.user_id, "c": company.company_id, "currency": currency},
  )
  invoice_id = uuid4()
  total = Decimal(total)
  paid = Decimal(paid_amount) if paid_amount is not None else (total if status == "paid" else Decimal(0))
  arrival = _next_arrival()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
         status, currency, exchange_rate, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge,
         is_credit_note, registration_journal_entry_id, approved_at)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, :invoice_date, :due_date, :invoice_date, :status, :currency, :rate,
              :total, 0, :total, :paid, :remaining, 'standard_25', false, :credit, :registration, :approved_at)
    """),
    {
      "id": invoice_id,
      "u": company.user_id,
      "c": company.company_id,
      "supplier": supplier_id,
      "arrival": arrival,
      "number": f"LF-{arrival}",
      "invoice_date": invoice_date,
      "due_date": due_date,
      "status": status,
      "currency": currency,
      "rate": None if exchange_rate is None else Decimal(str(exchange_rate)),
      "total": total,
      "paid": paid,
      "remaining": js_round2(total - paid),
      "credit": is_credit_note,
      "registration": registration_entry_id,
      "approved_at": approved_at,
    },
  )
  return invoice_id


def cash_payment_lines(amount: Decimal | int, *, cost_account: str = "5410", vat_account: str = "2640") -> list[Line]:
  """Kontantmetoden: the cost and the input moms against the bank account."""
  amount = Decimal(amount)
  vat = js_round2(amount * Decimal("0.2"))
  return [Line(cost_account, debit_amount=js_round2(amount - vat)), Line(vat_account, debit_amount=vat), Line("1930", credit_amount=amount)]


def accrual_payment_lines(amount: Decimal | int) -> list[Line]:
  """Faktureringsmetoden: leverantörsskulder against the bank account."""
  return [Line("2440", debit_amount=Decimal(amount)), Line("1930", credit_amount=Decimal(amount))]


async def seed_voucher(
  session: AsyncSession,
  company: Seeded,
  lines: Sequence[Line],
  *,
  entry_date: date = date(2026, 5, 5),
  source_type: str = "import",
  fiscal_period_id: UUID | None = None,
  description: str = "Betalning leverantör",
  source_id: UUID | None = None,
) -> UUID:
  return await insert_posted_journal_entry(
    session,
    company,
    voucher_number=random.randint(1, 999_999),
    entry_date=entry_date,
    description=description,
    source_type=source_type,
    source_id=source_id,
    fiscal_period_id=fiscal_period_id,
    lines=lines,
  )


async def seed_voucher_with_labelled_bank_line(session: AsyncSession, company: Seeded, *, sek_amount: int, currency: str, amount_in_currency: int) -> UUID:
  """A posted kontantmetod payment whose bank line carries document-currency metadata (currency + amount_in_currency):
  draft, lines, post, so every accounting guard stays on."""
  entry_id = await insert_draft_journal_entry(
    session, company, entry_date=date(2026, 4, 28), description="Betalning leverantör", voucher_number=random.randint(1, 999_999)
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
      VALUES (:je, '4010', :sek, 0, 'SEK', NULL, 0), (:je, '1930', 0, :sek, :currency, :aic, 1)
    """),
    {"je": entry_id, "sek": sek_amount, "currency": currency, "aic": amount_in_currency},
  )
  await post(session, entry_id)
  return entry_id


async def seed_posted_cutoff(session: AsyncSession, company: Seeded, *, kind: str = "payable", cost_account: str = "5410", amount: int = 1000) -> UUID:
  """The payable (or receivable) half of a posted kontantmetoden cut-off for the seeded 2026 year."""
  entry_id = await seed_voucher(
    session,
    company,
    [Line(cost_account, debit_amount=amount), Line("2440", credit_amount=amount)],
    entry_date=date(2026, 12, 31),
    source_type="year_end",
    source_id=company.fiscal_period_id,
    description="Leverantörsskulder bokslut (kontantmetoden)",
  )
  await session.execute(
    text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :fp, :kind, :je)"),
    {"c": company.company_id, "fp": company.fiscal_period_id, "kind": kind, "je": entry_id},
  )
  return entry_id


async def payment_rows(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT amount, payment_date::text AS payment_date, currency, journal_entry_id, transaction_id, notes, user_id, payment_exchange_rate
        FROM supplier_invoice_payments WHERE supplier_invoice_id = :id ORDER BY created_at, xmin::text::bigint, id
    """),
    {"id": invoice_id},
  )
  return [dict(r) for r in rows.mappings()]


async def close_and_lock(session: AsyncSession, fiscal_period_id: UUID) -> None:
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now(), locked_at = now() WHERE id = :id"), {"id": fiscal_period_id})
