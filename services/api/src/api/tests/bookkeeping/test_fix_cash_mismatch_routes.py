"""Port of src/app/api/bookkeeping/fix-cash-mismatch/__tests__/route.test.ts (5).

The affected payment is real rows: a customer invoice with its own accrual verifikat, a posted cash-path payment
verifikat (source_type 'invoice_cash_payment') for it, the invoice_payments row and the bank transaction. As in the
TS, reverse_entry and create_invoice_payment_journal_entry are replaced (the engine lands with bookkeeping.api.05);
the relinks are read back from the database.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine, invoice_entries
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/fix-cash-mismatch"


@dataclass
class Affected:
  invoice_id: UUID
  cash_entry_id: UUID
  payment_id: UUID
  transaction_id: UUID


async def seed_affected_payment(session: AsyncSession, user: User, company: UUID) -> Affected:
  period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
  seeded = Seeded(user.id, company, period)
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Acme AB', 'swedish_business')"),
    {"id": customer_id, "u": user.id, "c": company},
  )
  invoice_je = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=1,
    entry_date=date(2026, 1, 2),
    lines=(Line("1510", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250)),
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
                            vat_treatment, vat_rate, status, paid_amount, remaining_amount, journal_entry_id)
      VALUES (:id, :u, :c, :customer, 'F-100', '2026-01-02', '2026-02-01', 'SEK', 1000, 250, 1250, 'standard_25', 25, 'paid', 1250, 0, :je)
    """),
    {"id": invoice_id, "u": user.id, "c": company, "customer": customer_id, "je": invoice_je},
  )
  cash_je = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=2,
    entry_date=date(2026, 1, 15),
    source_type="invoice_cash_payment",
    source_id=invoice_id,
    lines=(Line("1930", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250)),
  )
  transaction_id = await insert_transaction(session, company, user.id, amount=1250, transaction_date=date(2026, 1, 15), journal_entry_id=cash_je)
  payment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id)
      VALUES (:id, :u, :c, :inv, '2026-01-15', 1250, 'SEK', :je, :tx)
    """),
    {"id": payment_id, "u": user.id, "c": company, "inv": invoice_id, "je": cash_je, "tx": transaction_id},
  )
  return Affected(invoice_id, cash_je, payment_id, transaction_id)


class Engine:
  def __init__(self) -> None:
    self.reversed: list[tuple[Any, ...]] = []
    self.clearings: list[tuple[Any, ...]] = []
    self.clearing_id: str = ""


@pytest.fixture
def fake_engine(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Engine:
  """reverseEntry resolves {id: storno}; createInvoicePaymentJournalEntry resolves a real posted clearing verifikat
  (the relinks reference it by foreign key)."""
  state = Engine()

  async def reverse_entry(*args: Any) -> dict[str, Any]:
    state.reversed.append(args)
    return {"id": "je-storno"}

  async def create_clearing(sess: AsyncSession, company_id: Any, user_id: Any, invoice: dict[str, Any], *args: Any) -> dict[str, Any]:
    state.clearings.append((company_id, user_id, invoice, *args))
    period = (await sess.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c LIMIT 1"), {"c": company_id})).scalar_one()
    entry = await insert_posted_journal_entry(
      sess,
      Seeded(user.id, company_id, period),
      voucher_number=3,
      entry_date=date(2026, 1, 15),
      lines=(Line("1930", debit_amount=1250), Line("1510", credit_amount=1250)),
    )
    state.clearing_id = str(entry)
    return {"id": str(entry)}

  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  monkeypatch.setattr(invoice_entries, "create_invoice_payment_journal_entry", create_clearing)
  return state


class TestFixCashMismatch:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, fake_engine: Engine) -> None:
    assert (await anonymous(app, "POST", URL, json={})).status_code == 401
    assert fake_engine.reversed == []

  async def test_returns_400_for_a_non_uuid_payment_id(self, client: httpx.AsyncClient, company: UUID, fake_engine: Engine) -> None:
    assert (await client.post(URL, json={"payment_id": "not-a-uuid"})).status_code == 400
    assert fake_engine.reversed == []

  async def test_returns_fixed_0_when_no_payments_are_affected(self, client: httpx.AsyncClient, company: UUID, fake_engine: Engine) -> None:
    res = await client.post(URL, json={})
    assert res.status_code == 200
    assert res.json() == {"fixed": 0, "results": []}
    assert fake_engine.reversed == []

  async def test_relinks_the_transaction_with_the_full_booked_triple_not_just_the_pointer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, fake_engine: Engine
  ) -> None:
    affected = await seed_affected_payment(session, user, company)
    res = await client.post(URL, json={})
    assert res.status_code == 200
    body = res.json()
    assert (body["fixed"], body["failed"]) == (1, 0)
    assert body["results"][0]["ok"] is True
    assert body["results"][0]["storno_journal_entry_id"] == "je-storno"
    assert body["results"][0]["new_journal_entry_id"] == fake_engine.clearing_id
    assert fake_engine.reversed[0][1:] == (company, user.id, str(affected.cash_entry_id))

    tx = (
      (
        await session.execute(
          text("SELECT journal_entry_id, is_business, category, reconciliation_method FROM transactions WHERE id = :id"), {"id": affected.transaction_id}
        )
      )
      .mappings()
      .one()
    )
    assert dict(tx) == {"journal_entry_id": UUID(fake_engine.clearing_id), "is_business": True, "category": "income_services", "reconciliation_method": None}

  async def test_keeps_the_payment_relink_to_journal_entry_id_only(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, fake_engine: Engine
  ) -> None:
    affected = await seed_affected_payment(session, user, company)
    before = (await session.execute(text("SELECT * FROM invoice_payments WHERE id = :id"), {"id": affected.payment_id})).mappings().one()
    await client.post(URL, json={})
    after = (await session.execute(text("SELECT * FROM invoice_payments WHERE id = :id"), {"id": affected.payment_id})).mappings().one()
    changed = {k for k in before if before[k] != after[k] and k != "updated_at"}
    assert changed == {"journal_entry_id"}
    assert str(after["journal_entry_id"]) == fake_engine.clearing_id


class TestListCashMismatch:
  async def test_lists_the_affected_payment(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    affected = await seed_affected_payment(session, user, company)
    res = await client.get(URL)
    assert res.status_code == 200
    [row] = res.json()["affected"]
    assert row["payment_id"] == str(affected.payment_id)
    assert row["invoice_number"] == "F-100"
    assert row["counterparty_name"] == "Acme AB"
    assert row["amount"] == 1250
    assert row["payment_date"] == "2026-01-15"
    assert row["transaction_id"] == str(affected.transaction_id)
