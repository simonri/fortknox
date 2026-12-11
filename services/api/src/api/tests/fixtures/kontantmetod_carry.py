"""Fixtures for the kontantmetod year-end carry suites (#3440, 20261018131100 / 20261018131110): the port of Accounted's
tests/pg/kontantmetod-carry-fixtures.ts.

A cash-method company with the closing year 2026 and the next year 2027 open, customer and supplier invoices, the
per-invoice carry verifikat and the storno the engine's reverseEntry writes. Every write runs in the test's session with
every accounting guard enabled (draft, lines, post), like fixtures/pg.py. Accounted committed each storno on its own;
here that is a savepoint, so a refused `mark_reversed` CAS still leaves the storno posted and the original intact.
"""

import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID, uuid4

from api.bookkeeping import kontantmetod_cutoff
from api.money import js_round2
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, post, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PERIOD_END = date(2026, 12, 31)


@dataclass(frozen=True, slots=True)
class CashCompany:
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  """The closing year, 2026."""
  next_period_id: UUID
  """The next year, 2027."""

  @property
  def seeded(self) -> Seeded:
    return Seeded(self.user_id, self.company_id, self.fiscal_period_id)


_seq = 0


def next_seq() -> int:
  """Unique per run and within it, for voucher and document numbers."""
  global _seq
  value = (int(time.time() * 1000) % 1_000_000) * 1000 + _seq
  _seq += 1
  return value


async def seed_cash_company(session: AsyncSession, method: Literal["cash", "accrual"] = "cash", *, sandbox: bool = False) -> CashCompany:
  seeded = await seed_company(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, accounting_method, is_sandbox) VALUES (:u, :c, :method, :sandbox)"),
    {"u": seeded.user_id, "c": seeded.company_id, "method": method, "sandbox": sandbox},
  )
  next_period_id = await insert_fiscal_period(
    session, seeded.user_id, seeded.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31)
  )
  return CashCompany(seeded.user_id, seeded.company_id, seeded.fiscal_period_id, next_period_id)


async def insert_customer_invoice(
  session: AsyncSession,
  company: CashCompany,
  *,
  subtotal: Decimal | int = 1000,
  vat: Decimal | int = 250,
  invoice_date: date = date(2026, 11, 15),
  status: str = "sent",
  credited_invoice_id: UUID | None = None,
  currency: str = "SEK",
  exchange_rate: Decimal | None = None,
  total_sek: Decimal | None = None,
) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": company.user_id, "c": company.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, exchange_rate, subtotal, vat_amount, total, total_sek,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount, credited_invoice_id)
      VALUES (:id, :u, :c, :customer, :number, :invoice_date, '2027-01-31',
              :currency, :rate, :subtotal, :vat, :total, :total_sek, 'standard_25', 25, :status, 0, :total, :credited)
    """),
    {
      "id": invoice_id,
      "u": company.user_id,
      "c": company.company_id,
      "customer": customer_id,
      "number": f"F-{next_seq()}",
      "invoice_date": invoice_date,
      "currency": currency,
      "rate": exchange_rate,
      "subtotal": subtotal,
      "vat": vat,
      "total": js_round2(Decimal(subtotal) + Decimal(vat)),
      "total_sek": total_sek,
      "status": status,
      "credited": credited_invoice_id,
    },
  )
  return invoice_id


async def insert_supplier_invoice(
  session: AsyncSession,
  company: CashCompany,
  *,
  subtotal: Decimal | int = 400,
  vat: Decimal | int = 100,
  invoice_date: date = date(2026, 11, 20),
  is_credit_note: bool = False,
  credited_invoice_id: UUID | None = None,
) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": company.user_id, "c": company.company_id},
  )
  invoice_id = uuid4()
  arrival_number = next_seq()
  total = js_round2(Decimal(subtotal) + Decimal(vat))
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note, credited_invoice_id)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, :invoice_date, '2027-01-31', :invoice_date, :status, 'SEK', NULL,
              :subtotal, :vat, :total, 0, :total, 'standard_25', false, :credit_note, :credited)
    """),
    {
      "id": invoice_id,
      "u": company.user_id,
      "c": company.company_id,
      "supplier": supplier_id,
      "arrival": arrival_number,
      "number": f"LF-{arrival_number}",
      "invoice_date": invoice_date,
      # A supplier credit note never takes the payable lifecycle states (supplier_invoices_credit_note_not_payable).
      "status": "credited" if is_credit_note else "registered",
      "subtotal": subtotal,
      "vat": vat,
      "total": total,
      "credit_note": is_credit_note,
      "credited": credited_invoice_id,
    },
  )
  return invoice_id


CUSTOMER_CARRY_LINES = (
  Line("1510", debit_amount=1250, credit_amount=0),
  Line("3001", debit_amount=0, credit_amount=1000),
  Line("2611", debit_amount=0, credit_amount=250),
)
"""Customer carry C: Dr 1510 1250 / Cr 3001 1000 / Cr 2611 250."""

SUPPLIER_CARRY_LINES = (
  Line("6110", debit_amount=400, credit_amount=0),
  Line("2641", debit_amount=100, credit_amount=0),
  Line("2440", debit_amount=0, credit_amount=500),
)
"""Supplier carry C_s: Dr 6110 400 / Dr 2641 100 / Cr 2440 500."""

_PERIOD = object()


async def post_carry(
  session: AsyncSession,
  company: CashCompany,
  *,
  lines: tuple[Line, ...] | None = None,
  supplier: bool = False,
  entry_date: date = PERIOD_END,
  source_type: str = "year_end",
  source_id: Any = _PERIOD,
  fiscal_period_id: UUID | None = None,
  description: str | None = None,
) -> UUID:
  """A posted per-invoice carry verifikat (not yet marked or linked). `source_id` defaults to the closing year; an
  explicit None writes NULL, as the TS's `undefined` vs `null`."""
  if description is None:
    description = "Leverantörsfaktura LF-1: obetald vid bokslut (kontantmetoden)" if supplier else "Kundfaktura F-1: obetald vid bokslut (kontantmetoden)"
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    fiscal_period_id=fiscal_period_id or company.fiscal_period_id,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=entry_date,
    description=description,
    source_type=source_type,
    source_id=company.fiscal_period_id if source_id is _PERIOD else source_id,
    lines=lines if lines is not None else (SUPPLIER_CARRY_LINES if supplier else CUSTOMER_CARRY_LINES),
  )


class LinkResult(TypedDict, total=False):
  ok: bool
  code: str
  marker_id: str
  kind: str
  journal_entry_id: str
  details: dict[str, Any]


async def record_link(
  session: AsyncSession,
  company: CashCompany,
  *,
  journal_entry_id: UUID,
  invoice_id: UUID | None = None,
  supplier_invoice_id: UUID | None = None,
) -> LinkResult:
  """record_kontantmetod_cutoff_link for the closing year."""
  result = await kontantmetod_cutoff.record_kontantmetod_cutoff_link(
    session, company.company_id, company.fiscal_period_id, journal_entry_id, invoice_id, supplier_invoice_id
  )
  return LinkResult(**result)  # type: ignore[typeddict-item]


async def carry_customer_invoice(session: AsyncSession, company: CashCompany, invoice_id: UUID, lines: tuple[Line, ...] = CUSTOMER_CARRY_LINES) -> UUID:
  """Post a carry and mark + link it in one go: a live carry."""
  carry_id = await post_carry(session, company, lines=lines)
  result = await record_link(session, company, journal_entry_id=carry_id, invoice_id=invoice_id)
  if not result.get("ok"):
    raise AssertionError(f"carry link failed: {result}")
  return carry_id


async def carry_supplier_invoice(
  session: AsyncSession, company: CashCompany, supplier_invoice_id: UUID, lines: tuple[Line, ...] = SUPPLIER_CARRY_LINES
) -> UUID:
  carry_id = await post_carry(session, company, lines=lines, supplier=True)
  result = await record_link(session, company, journal_entry_id=carry_id, supplier_invoice_id=supplier_invoice_id)
  if not result.get("ok"):
    raise AssertionError(f"carry link failed: {result}")
  return carry_id


async def post_storno(session: AsyncSession, company: CashCompany, entry_id: UUID, *, on: date = PERIOD_END, fiscal_period_id: UUID | None = None) -> UUID:
  """The storno reverseEntry writes, first half: a posted mirror (source_type 'storno', reverses_id) dated `on`, in a
  savepoint of its own as the engine commits it, so a refused CAS (mark_reversed) leaves it posted."""
  storno_id = uuid4()
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO journal_entries
          (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
           entry_date, description, source_type, source_id, reverses_id, status)
        SELECT :id, e.user_id, e.company_id, :fp, :number, 'A', :d,
               'Makulering: ' || e.description, 'storno', e.source_id, e.id, 'draft'
          FROM journal_entries e WHERE e.id = :original
      """),
      {"id": storno_id, "fp": fiscal_period_id or company.fiscal_period_id, "number": next_seq() % 1_000_000_000, "d": on, "original": entry_id},
    )
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, sort_order)
        SELECT :id, l.account_number, l.credit_amount, l.debit_amount, l.currency, l.sort_order
          FROM journal_entry_lines l WHERE l.journal_entry_id = :original
      """),
      {"id": storno_id, "original": entry_id},
    )
    await post(session, storno_id)
  return storno_id


async def mark_reversed(session: AsyncSession, entry_id: UUID, storno_id: UUID) -> None:
  """reverseEntry's second half: the CAS that marks the original reversed."""
  await session.execute(
    text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id AND status = 'posted'"),
    {"storno": storno_id, "id": entry_id},
  )


async def storno_entry(session: AsyncSession, company: CashCompany, entry_id: UUID, *, on: date = PERIOD_END, fiscal_period_id: UUID | None = None) -> UUID:
  """Both halves: a storno of `entry_id` dated `on`."""
  storno_id = await post_storno(session, company, entry_id, on=on, fiscal_period_id=fiscal_period_id)
  await mark_reversed(session, entry_id, storno_id)
  return storno_id


async def entry_status(session: AsyncSession, entry_id: UUID) -> str:
  return await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id)


async def invoice_link(session: AsyncSession, invoice_id: UUID) -> UUID | None:
  return await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :id", id=invoice_id)


async def supplier_invoice_link(session: AsyncSession, supplier_invoice_id: UUID) -> UUID | None:
  return await scalar(session, "SELECT registration_journal_entry_id FROM supplier_invoices WHERE id = :id", id=supplier_invoice_id)


async def marker_kinds(session: AsyncSession, company_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT kind FROM kontantmetod_cutoff_entries WHERE company_id = :c ORDER BY kind"), {"c": company_id})
  return list(rows.scalars())


async def live_carry(session: AsyncSession, invoice_id: UUID | None, supplier_invoice_id: UUID | None) -> list[UUID]:
  rows = await session.execute(
    text("SELECT journal_entry_id FROM public.kontantmetod_live_carry(CAST(:i AS uuid), CAST(:s AS uuid))"),
    {"i": invoice_id, "s": supplier_invoice_id},
  )
  return list(rows.scalars())


async def insert_invoice_payment_row(session: AsyncSession, company: CashCompany, invoice_id: UUID, payment_date: date, amount: Decimal | int = 1250) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency)
    VALUES (:u, :c, :invoice, :d, :amount, 'SEK') RETURNING id
    """,
    u=company.user_id,
    c=company.company_id,
    invoice=invoice_id,
    d=payment_date,
    amount=amount,
  )


async def insert_supplier_payment_row(
  session: AsyncSession, company: CashCompany, supplier_invoice_id: UUID, payment_date: date, amount: Decimal | int = 500
) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency)
    VALUES (:u, :c, :invoice, :d, :amount, 'SEK') RETURNING id
    """,
    u=company.user_id,
    c=company.company_id,
    invoice=supplier_invoice_id,
    d=payment_date,
    amount=amount,
  )
