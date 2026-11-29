"""Port of Accounted's src/components/invoices/__tests__/new-invoice-editor-query-shape.test.ts (invoicing.web.03).

The TS pinned the source of NewInvoiceEditor's copy load: its supabase-js reads of `invoices` (filtered on the id and
the company) and `invoice_items` (filtered on the parent invoice only, since the table has no company_id column and a
filter on it made PostgREST answer 42703 for every company). In Fortknox the browser has no table access: the copy
load reads GET /invoices/{id} (api.invoices.detail_reads, invoicing.web.01), which embeds the lines, and web.06's
NewInvoiceEditor uses it (DECISIONS invoicing.web.03). The three cases pin the same three properties on that route.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _item(session: AsyncSession, invoice: UUID, sort_order: int, description: str) -> None:
  await session.execute(
    text(
      "INSERT INTO invoice_items (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate)"
      + " VALUES (:id, :invoice_id, :sort_order, :description, 1, 'st', 100, 100, 25)"
    ),
    {"id": uuid4(), "invoice_id": invoice, "sort_order": sort_order, "description": description},
  )


class TestNewInvoiceEditorCopySourceQueryShape:
  async def test_the_lines_load_for_the_companys_own_invoice(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # invoice_items has no company_id: a read that filtered on it failed for every company.
    source = await insert_invoice(session, company, user.id, invoice_number="F1001", status="sent")
    await _item(session, source, 1, "Konsulttimmar")

    response = await client.get(f"/invoices/{source}")

    assert response.status_code == 200
    assert [i["description"] for i in response.json()["data"]["items"]] == ["Konsulttimmar"]

  async def test_the_lines_are_scoped_to_the_parent_invoice(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    source = await insert_invoice(session, company, user.id, invoice_number="F1001", status="sent")
    sibling = await insert_invoice(session, company, user.id, invoice_number="F1002", status="sent")
    await _item(session, source, 1, "Källans rad")
    await _item(session, sibling, 1, "Annan fakturas rad")

    items = (await client.get(f"/invoices/{source}")).json()["data"]["items"]

    assert [i["description"] for i in items] == ["Källans rad"]
    assert all(i["invoice_id"] == str(source) for i in items)

  async def test_the_source_invoice_is_looked_up_in_the_active_company_only(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_invoice(session, other, user.id, invoice_number="F9", status="sent")
    await _item(session, foreign, 1, "Annat bolags rad")

    response = await client.get(f"/invoices/{foreign}")

    assert response.status_code == 404
    assert "Annat bolags rad" not in response.text
