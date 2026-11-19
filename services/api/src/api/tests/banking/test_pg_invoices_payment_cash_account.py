"""Port of tests/pg/invoices-payment-cash-account.pg.test.ts (3): migration 20260904011000,
invoices.payment_cash_account_id (FK, SET NULL, composite same-company FK) and invoices.payment_details (an object
snapshot), all kept in the baseline schema."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.banking.pg_world import insert_cash_account, rows
from api.tests.fixtures.pg import insert_company, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_customer(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO public.customers (id, company_id, user_id, name, customer_type) VALUES (:id, :c, :u, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "c": company_id, "u": user_id},
  )
  return customer_id


async def insert_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, customer_id: UUID, extra: dict[str, Any] | None = None) -> UUID:
  invoice_id = uuid4()
  values: dict[str, Any] = {
    "id": invoice_id,
    "company_id": company_id,
    "user_id": user_id,
    "customer_id": customer_id,
    "invoice_date": "2026-09-01",
    "due_date": "2026-10-01",
    "status": "draft",
    "currency": "SEK",
    "subtotal": 100,
    "vat_amount": 25,
    "total": 125,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "paid_amount": 0,
    "remaining_amount": 125,
    **(extra or {}),
  }

  def param(key: str) -> str:
    if key in ("invoice_date", "due_date"):
      return f"CAST(CAST(:{key} AS text) AS date)"
    if key == "payment_details":
      return f"CAST(CAST(:{key} AS text) AS jsonb)"
    return f":{key}"

  await session.execute(text(f"INSERT INTO public.invoices ({', '.join(values)}) VALUES ({', '.join(param(k) for k in values)})"), values)
  return invoice_id


class TestInvoicePayeeColumns:
  async def test_stores_the_choice_and_the_snapshot_deleting_the_account_nulls_the_reference_but_keeps_the_snapshot(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    customer_id = await insert_customer(session, company_id, user_id)
    account = await insert_cash_account(session, company_id, "1931")
    invoice_id = await insert_invoice(
      session, company_id, user_id, customer_id, {"payment_cash_account_id": account, "payment_details": json.dumps({"bankgiro": "5050-1055"})}
    )

    await session.execute(text("DELETE FROM public.cash_accounts WHERE id = :id"), {"id": account})
    found = await rows(session, "SELECT payment_cash_account_id, payment_details FROM public.invoices WHERE id = :id", id=invoice_id)
    assert found[0]["payment_cash_account_id"] is None
    assert found[0]["payment_details"] == {"bankgiro": "5050-1055"}

  async def test_rejects_a_non_object_snapshot_and_an_account_id_that_does_not_exist(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    customer_id = await insert_customer(session, company_id, user_id)
    async with refused(session, "payment_details"):
      await insert_invoice(session, company_id, user_id, customer_id, {"payment_details": json.dumps(["not", "an", "object"])})
    async with refused(session, "foreign key"):
      await insert_invoice(session, company_id, user_id, customer_id, {"payment_cash_account_id": uuid4()})

  async def test_rejects_another_companys_cash_account_composite_same_company_fk(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    other_company_id = await insert_company(session, user_id, name="Annat AB")
    customer_id = await insert_customer(session, company_id, user_id)
    foreign = await insert_cash_account(session, other_company_id, "1930")
    async with refused(session, "invoices_payment_cash_account_same_company"):
      await insert_invoice(session, company_id, user_id, customer_id, {"payment_cash_account_id": foreign})
