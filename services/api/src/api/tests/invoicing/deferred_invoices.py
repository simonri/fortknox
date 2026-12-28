"""A company that books customer invoices in a separate step (faktureringsmetoden with defer_invoice_booking), and an
invoice it sent without a verifikat: what the sale-first door tests start from."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.public_v1 import service as public_v1
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from api.tests.invoicing.owner_fakes import PUBLIC_V1_FAKES
from api.tests.parties.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def deferring_company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company: UUID, user: User, *, defer: bool = True) -> None:
  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", PUBLIC_V1_FAKES["check_period_lock"])
  await upsert_settings(session, company, user.id, accounting_method="accrual", entity_type="aktiebolag", defer_invoice_booking=defer, ore_rounding=True)
  await insert_accounts(session, company, user.id, "1510", "1930", "2611", "3001", "3740")
  await insert_fiscal_period(session, user.id, company)


async def ore_invoice(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  """F-1043: 799,80 + 199,95 moms = 999,75."""
  values: dict[str, Any] = {
    "invoice_number": "F-1043",
    "status": "sent",
    "invoice_date": date(2026, 9, 10),
    "subtotal": Decimal("799.8"),
    "vat_amount": Decimal("199.95"),
    "total": Decimal("999.75"),
    "paid_amount": Decimal(0),
    "remaining_amount": Decimal("999.75"),
    **columns,
  }
  invoice_id = await insert_invoice(session, company, user.id, customer_id=await insert_customer(session, company, user.id, "Kund AB"), **values)
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Konsult', 1, 'st', 799.8, 799.8, 25, 199.95)
    """),
    {"i": invoice_id},
  )
  return invoice_id


async def book_rounded_sale(session: AsyncSession, company: UUID, user: User, invoice_id: UUID) -> None:
  """The invoice's own verifikat as Fortnox books it: 1510 at the rounded "Att betala", 1 000, and the 0,25 on 3740."""
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
  verifikat = await insert_posted_journal_entry(
    session,
    Seeded(user.id, company, period),
    voucher_number=1,
    entry_date=date(2026, 9, 10),
    source_type="invoice_created",
    lines=(
      Line("1510", debit_amount=Decimal(1000)),
      Line("3001", credit_amount=Decimal("799.8")),
      Line("2611", credit_amount=Decimal("199.95")),
      Line("3740", credit_amount=Decimal("0.25")),
    ),
  )
  await session.execute(text("UPDATE invoices SET journal_entry_id = :je WHERE id = :id"), {"je": verifikat, "id": invoice_id})


async def entry_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
