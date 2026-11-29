"""The RLS policies of invoicing's child tables, as app scope (invoicing gate; db_objects policy rows).

invoice_items, recurring_invoice_schedule_items and rot_rut_payout_request_items carry no company_id: Accounted's
policies joined each row to its parent (the invoice, the schedule, the begäran) and required the parent's company to be
one of the caller's (reads) or the active company (writes). Fortknox has no client database role (PLAN 4.1 step 4), so
the child rows are only reached through their parent, which every route reads scoped to the active company. Here
another company's parent, its lines included, is invisible and cannot be changed or deleted from the active company.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from api.tests.invoicing.test_recurring_routes import insert_schedule
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _foreign_company(session: AsyncSession, other_user: User) -> UUID:
  """Another tenant's company: the test user is not a member."""
  return await make_company(session, other_user, name="Other AB")


async def _count(session: AsyncSession, sql: str, **values: Any) -> int:
  return (await session.execute(text(sql), values)).scalar_one()


class TestInvoiceItems:
  async def _foreign_draft(self, session: AsyncSession, other_user: User) -> UUID:
    other = await _foreign_company(session, other_user)
    invoice = await insert_invoice(session, other, other_user.id, invoice_date=date(2026, 6, 1))
    await session.execute(
      text("""
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
        VALUES (:i, 0, 'Konsult', 1, 'st', 1000, 1000, 25, 250)
      """),
      {"i": invoice},
    )
    return invoice

  async def _lines(self, session: AsyncSession, invoice: UUID) -> list[tuple[Any, ...]]:
    rows = await session.execute(text("SELECT description, quantity, unit_price FROM invoice_items WHERE invoice_id = :i"), {"i": invoice})
    return [tuple(r) for r in rows.all()]

  async def test_another_companys_lines_are_not_read(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User) -> None:
    invoice = await self._foreign_draft(session, other_user)
    assert (await client.get(f"/invoices/{invoice}")).status_code == 404

  async def test_another_companys_lines_are_not_replaced(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User) -> None:
    invoice = await self._foreign_draft(session, other_user)
    before = await self._lines(session, invoice)
    customer = (await session.execute(text("SELECT customer_id FROM invoices WHERE id = :i"), {"i": invoice})).scalar_one()
    body = {
      "customer_id": str(customer),
      "invoice_date": "2026-06-01",
      "due_date": "2026-07-01",
      "currency": "SEK",
      "items": [{"description": "Kapad", "quantity": 9, "unit": "st", "unit_price": 1, "vat_rate": 25}],
    }
    res = await client.patch(f"/invoices/{invoice}", json=body)
    assert res.status_code == 404, res.text
    assert await self._lines(session, invoice) == before

  async def test_another_companys_lines_are_not_deleted(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User) -> None:
    invoice = await self._foreign_draft(session, other_user)
    assert (await client.delete(f"/invoices/{invoice}")).status_code == 404
    assert len(await self._lines(session, invoice)) == 1


class TestRecurringScheduleItems:
  async def _foreign_schedule(self, session: AsyncSession, other_user: User) -> UUID:
    other = await _foreign_company(session, other_user)
    customer = await insert_customer(session, other, other_user.id)
    return await insert_schedule(session, other, other_user, customer)

  async def _lines(self, session: AsyncSession, schedule: UUID) -> list[tuple[Any, ...]]:
    rows = await session.execute(text("SELECT description, quantity, unit_price FROM recurring_invoice_schedule_items WHERE schedule_id = :s"), {"s": schedule})
    return [tuple(r) for r in rows.all()]

  async def test_another_companys_schedule_lines_are_not_read(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User) -> None:
    schedule = await self._foreign_schedule(session, other_user)
    assert (await client.get(f"/invoices/recurring/{schedule}")).status_code == 404
    listed = (await client.get("/invoices/recurring")).json()
    assert str(schedule) not in str(listed)

  async def test_another_companys_schedule_lines_are_not_replaced(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User
  ) -> None:
    schedule = await self._foreign_schedule(session, other_user)
    before = await self._lines(session, schedule)
    res = await client.patch(
      f"/invoices/recurring/{schedule}", json={"items": [{"description": "Kapad", "quantity": 9, "unit": "st", "unit_price": 1, "vat_rate": 25}]}
    )
    assert res.status_code == 404, res.text
    assert await self._lines(session, schedule) == before

  async def test_another_companys_schedule_lines_are_not_deleted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User
  ) -> None:
    schedule = await self._foreign_schedule(session, other_user)
    # The TS delete answered success whatever it matched (.eq company_id): nothing of the other company is removed.
    assert (await client.delete(f"/invoices/recurring/{schedule}")).status_code == 200
    assert len(await self._lines(session, schedule)) == 1


class TestRotRutPayoutRequestItems:
  async def test_another_companys_begaran_lines_are_not_read(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User) -> None:
    other = await _foreign_company(session, other_user)
    invoice = await insert_invoice(session, other, other_user.id, status="sent", invoice_number="F-1")
    request_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, requested_total, file_name)
        VALUES (:id, :c, :u, 'rot', 'ROT 2026-07', 3000, 'rot.xml')
      """),
      {"id": request_id, "c": other, "u": other_user.id},
    )
    await session.execute(
      text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, :a)"),
      {"r": request_id, "i": invoice, "a": Decimal(3000)},
    )
    listed = (await client.get("/rot-rut/payout-requests")).json()
    assert str(request_id) not in str(listed)
    assert (await client.get(f"/invoices/{invoice}/rot-rut-payout-items")).json().get("data") in (None, [])
    assert await _count(session, "SELECT count(*) FROM rot_rut_payout_request_items WHERE request_id = :r", r=request_id) == 1
