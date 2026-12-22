"""Port of three pg suites over one plain nullable column each of the customer card:

- tests/pg/customer-invoice-marking.pg.test.ts (3 cases): customers.invoice_marking, Märkning (crm#1477)
- tests/pg/customer-invoice-reference.pg.test.ts (3 cases): customers.invoice_reference, Fakturareferens (crm#1200)
- tests/pg/customer-invoice-send-way.pg.test.ts (5 cases): customers.invoice_send_way, Skickas som

Each is NULL on a customer written without one and written by a member of the company only. The first two are copied
into the invoice when it is written, so a later change to the card leaves an issued invoice as it was. The send way is
one of company_settings.invoice_send_order's ways, held by customers_invoice_send_way_check for every writer.

The RLS half (a member writes, a stranger touches no row) is the app's company scope over the ORM.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.parties import Customer
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SEND_WAY_CHECK = "customers_invoice_send_way_check"


async def insert_customer(session: AsyncSession, s: Seeded, **columns: str | None) -> UUID:
  values = {"user_id": s.user_id, "company_id": s.company_id, "name": "Kund AB", "customer_type": "swedish_business", **columns}
  return await scalar(session, f"INSERT INTO customers ({', '.join(values)}) VALUES ({', '.join(f':{c}' for c in values)}) RETURNING id", **values)


async def card(session: AsyncSession, column: str, customer_id: UUID) -> str | None:
  return await scalar(session, f"SELECT {column} FROM customers WHERE id = :id", id=customer_id)


async def set_card(session: AsyncSession, column: str, customer_id: UUID, value: str) -> None:
  await session.execute(text(f"UPDATE customers SET {column} = :v WHERE id = :id"), {"v": value, "id": customer_id})


async def write_as(session: AsyncSession, s: Seeded, customer_id: UUID, column: str, value: str) -> list[str | None]:
  """The card's column written by a user in their own company; the values of the rows it touched."""
  async with company_scope(session, s.user_id, s.company_id):
    result = await session.execute(
      update(Customer)
      .where(Customer.id == customer_id)
      .values({column: value})
      .returning(getattr(Customer, column))
      .execution_options(synchronize_session=False)
    )
    return list(result.scalars().all())


@pytest.mark.parametrize("column", ["invoice_marking", "invoice_reference", "invoice_send_way"])
async def test_is_null_on_a_customer_written_without_one(session: AsyncSession, column: str) -> None:
  assert await card(session, column, await insert_customer(session, await seed_company(session))) is None


@pytest.mark.parametrize(
  ("column", "own", "foreign"),
  [("invoice_marking", "4500012345", "X"), ("invoice_reference", "KST 4410", "X"), ("invoice_send_way", "peppol", "email")],
)
async def test_is_written_by_a_member_of_the_company_and_not_by_anyone_else(session: AsyncSession, column: str, own: str, foreign: str) -> None:
  s = await seed_company(session)
  customer_id = await insert_customer(session, s)
  stranger = await seed_company(session)

  assert await write_as(session, s, customer_id, column, own) == [own]
  assert await write_as(session, stranger, customer_id, column, foreign) == []
  assert await card(session, column, customer_id) == own


@pytest.mark.parametrize(
  ("column", "invoice_column", "issued", "changed"),
  [("invoice_marking", "invoice_marking", "4500012345", "4500067890"), ("invoice_reference", "your_reference", "KST 4410", "KST 5520")],
)
async def test_leaves_an_issued_invoice_alone_when_the_card_changes(
  session: AsyncSession, column: str, invoice_column: str, issued: str, changed: str
) -> None:
  s = await seed_company(session)
  customer_id = await insert_customer(session, s)
  await set_card(session, column, customer_id, issued)
  invoice_id = uuid4()
  await session.execute(
    text(f"""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal,
                            vat_amount, total, paid_amount, remaining_amount, vat_treatment, {invoice_column})
      VALUES (:id, :u, :c, :customer, :number, '2026-10-01', '2026-10-31', 'sent', 'SEK', 1000, 250, 1250, 0, 1250, 'standard', :issued)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}", "issued": issued},
  )

  await set_card(session, column, customer_id, changed)

  assert await scalar(session, f"SELECT {invoice_column} FROM invoices WHERE id = :id", id=invoice_id) == issued


class TestTheSendWayCheck:
  async def test_is_validated_after_a_full_replay(self, session: AsyncSession) -> None:
    validated = await session.execute(
      text("SELECT convalidated FROM pg_constraint WHERE conname = :name AND conrelid = 'public.customers'::regclass"), {"name": SEND_WAY_CHECK}
    )
    assert validated.scalars().all() == [True]

  async def test_takes_each_way_of_the_company_send_order_and_null(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for way in ("peppol", "kivra", "billo", "email", None):
      customer_id = await insert_customer(session, s, invoice_send_way=way)
      assert await card(session, "invoice_send_way", customer_id) == way

  async def test_refuses_anything_else_on_insert_and_on_update(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for way in ("manual", "post", "Peppol", ""):
      async with refused(session, SEND_WAY_CHECK):
        await insert_customer(session, s, invoice_send_way=way)
    customer_id = await insert_customer(session, s, invoice_send_way="email")
    async with refused(session, SEND_WAY_CHECK):
      await set_card(session, "invoice_send_way", customer_id, "fax")
    assert await card(session, "invoice_send_way", customer_id) == "email"
