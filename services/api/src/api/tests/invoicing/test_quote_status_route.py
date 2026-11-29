"""Port of src/app/api/invoices/[id]/quote-status/__tests__/route.test.ts (9): POST /invoices/{id}/quote-status.

The quote rows are inserted. The "live kundorder" case is the real decision guard trigger
(trg_invoices_quote_decision_guard) refusing the write because a sales order made from the quote exists.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, invoice_row
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

QUOTE_ID = UUID("7d9f0b55-0a3e-4b4c-9c55-1f1d2e3a4b5c")


async def insert_quote(session: AsyncSession, company: UUID, user_id: UUID, **columns: Any) -> UUID:
  values: dict[str, Any] = {"id": QUOTE_ID, "document_type": "quote", "status": "sent", "quote_status": "open", "invoice_number": "OF-001", **columns}
  return await insert_invoice(session, company, user_id, **values)


def post(client: httpx.AsyncClient, body: Any) -> Any:
  return client.post(f"/invoices/{QUOTE_ID}/quote-status", json=body)


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", f"/invoices/{QUOTE_ID}/quote-status", json={"status": "accepted"})).status_code == 401


async def test_returns_400_on_an_unknown_status(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await post(client, {"status": "expired"})).status_code == 400


async def test_returns_404_when_the_quote_does_not_exist_in_the_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  other = await make_company(session, user, name="Other AB", active=False)
  await insert_quote(session, other, user.id)
  assert (await post(client, {"status": "accepted"})).status_code == 404


async def test_returns_400_when_the_document_is_not_a_quote(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_quote(session, company, user.id, document_type="invoice", quote_status=None, invoice_number="F001")
  res = await post(client, {"status": "accepted"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_NOT_A_QUOTE"


async def test_returns_400_when_the_quote_is_cancelled(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_quote(session, company, user.id, status="cancelled")
  res = await post(client, {"status": "declined"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_NOT_DECIDABLE"


async def test_returns_409_once_an_invoice_exists_for_the_quote(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_quote(session, company, user.id, quote_status="accepted")
  invoice_id = await insert_invoice(session, company, user.id, status="draft", invoice_number="F-042", converted_from_id=QUOTE_ID)
  res = await post(client, {"status": "declined"})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_INVOICED"
  assert res.json()["error"]["details"] == {"invoiceId": str(invoice_id), "invoiceNumber": "F-042"}


async def test_maps_the_decision_guard_trigger_to_409_invoice_quote_already_ordered_when_a_live_kundorder_locks_the_quote(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_quote(session, company, user.id, quote_status="accepted")
  customer = (await invoice_row(session, QUOTE_ID))["customer_id"]
  await session.execute(
    text("""
      INSERT INTO sales_orders (company_id, user_id, customer_id, order_number, order_date, status, source_invoice_id)
      VALUES (:c, :u, :cu, 'KO-001', '2026-05-01', 'draft', :q)
    """),
    {"c": company, "u": user.id, "cu": customer, "q": QUOTE_ID},
  )
  res = await post(client, {"status": "declined"})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_ORDERED"


async def test_records_an_acceptance_with_a_decided_at_timestamp(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_quote(session, company, user.id)
  res = await post(client, {"status": "accepted"})
  assert res.status_code == 200
  assert res.json()["data"]["quote_status"] == "accepted"
  row = await invoice_row(session, QUOTE_ID)
  assert row["quote_status"] == "accepted"
  assert row["quote_decided_at"] is not None
  assert isinstance(res.json()["data"]["quote_decided_at"], str)


async def test_reopening_clears_decided_at(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_quote(session, company, user.id, quote_status="declined", quote_decided_at=datetime(2026, 5, 2, 10, tzinfo=UTC))
  res = await post(client, {"status": "open"})
  assert res.status_code == 200
  row = await invoice_row(session, QUOTE_ID)
  assert row["quote_status"] == "open"
  assert row["quote_decided_at"] is None
