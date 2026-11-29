"""Port of src/app/api/supplier-invoices/[id]/__tests__/route.test.ts (15): DELETE and GET /supplier-invoices/{id}.

The TS queued the existence fetch and the payment, schedule and batch lookups; here they are rows, and a lookup that
errored (a PostgREST error without a code) is a failing statement the case patches into manage.attempt. "Only the existence fetch
ran, no item deletion" becomes: the invoice and its items are still there.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts.ops import DbResult
from api.models.user import User
from api.supplier_invoices import manage
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import insert_si, put, rows
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def exists(session: AsyncSession, invoice_id: str) -> bool:
  return bool(await rows(session, "SELECT 1 FROM supplier_invoices WHERE id = :id", id=invoice_id))


async def with_item(session: AsyncSession, invoice_id: str) -> None:
  await put(session, "supplier_invoice_items", {"supplier_invoice_id": invoice_id, "description": "Rad", "account_number": "4010", "line_total": 100})


def failing_lookup(monkeypatch: pytest.MonkeyPatch, table: str) -> None:
  real = manage.attempt

  async def attempt(session: Any, sql: Any, params: Any = None) -> DbResult:
    if f"FROM {table}" in str(sql):
      return DbResult(rows=[], error=RpcRaise("permission denied", "XX000"))
    return await real(session, sql, params)

  monkeypatch.setattr(manage, "attempt", attempt)


# ── DELETE ──────────────────────────────────────────────────────────────────────────────────────────────────────────


async def test_delete_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "DELETE", f"/supplier-invoices/{uuid4()}")).status_code == 401


async def test_delete_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.delete(f"/supplier-invoices/{uuid4()}")).status_code == 404


async def test_delete_blocks_deletion_of_credit_notes(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="credited", is_credit_note=True)
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 400
  assert await exists(session, invoice)


async def test_delete_blocks_deletion_when_a_registration_journal_entry_exists(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  entry = await posted_entry(session, company, user)
  invoice = await insert_si(session, company, user.id, registration_journal_entry_id=str(entry))
  await with_item(session, invoice)
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_DELETE_HAS_BOOKING"
  assert res.json()["error"]["details"]["reason"] == "registration_journal_entry"
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)


async def test_delete_blocks_deletion_when_a_payment_row_references_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue")
  await with_item(session, invoice)
  payment = await put(
    session,
    "supplier_invoice_payments",
    {"user_id": user.id, "company_id": company, "supplier_invoice_id": invoice, "payment_date": "2024-06-10", "amount": 100, "currency": "SEK"},
  )
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_DELETE_HAS_BOOKING"
  assert error["details"]["reason"] == "payments"
  assert error["details"]["paymentId"] == str(payment["id"])
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)


async def test_delete_blocks_deletion_when_an_accrual_schedule_references_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  from api.tests.banking.conftest import replica

  invoice = await insert_si(session, company, user.id)
  await with_item(session, invoice)
  schedule_id = str(uuid4())
  async with replica(session):
    await put(
      session,
      "accrual_schedules",
      {
        "id": schedule_id,
        "company_id": company,
        "user_id": user.id,
        "supplier_invoice_id": invoice,
        "direction": "expense",
        "description": "Licens",
        "total_amount": 1200,
        "target_account": "6540",
        "balance_account": "1790",
        "period_start": "2024-06-01",
        "period_end": "2024-12-31",
        "months": 7,
      },
    )
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_DELETE_HAS_BOOKING"
  assert error["details"]["reason"] == "accrual_schedule"
  assert error["details"]["scheduleId"] == schedule_id
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)


async def test_delete_blocks_deletion_for_a_paid_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="paid", remaining_amount=0, paid_amount=12500)
  assert (await client.delete(f"/supplier-invoices/{invoice}")).status_code == 400


async def test_delete_fails_closed_when_the_payment_lookup_errors(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  invoice = await insert_si(session, company, user.id)
  await with_item(session, invoice)
  failing_lookup(monkeypatch, "supplier_invoice_payments")
  assert (await client.delete(f"/supplier-invoices/{invoice}")).status_code == 500
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)


async def test_delete_fails_closed_when_the_accrual_schedule_lookup_errors(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  invoice = await insert_si(session, company, user.id)
  await with_item(session, invoice)
  failing_lookup(monkeypatch, "accrual_schedules")
  assert (await client.delete(f"/supplier-invoices/{invoice}")).status_code == 500
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)


async def test_delete_deletes_an_unbooked_registered_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id)
  await with_item(session, invoice)
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert not await exists(session, invoice)


async def test_delete_deletes_an_unbooked_unpaid_overdue_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue")
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert not await exists(session, invoice)


# ── GET ─────────────────────────────────────────────────────────────────────────────────────────────────────────────


async def test_get_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", f"/supplier-invoices/{uuid4()}")).status_code == 401


async def test_get_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/missing")
  assert res.status_code == 404
  assert res.json() == {"error": "Supplier invoice not found"}


async def test_get_hydrates_the_credited_original_of_a_credit_note_with_a_company_scoped_lookup(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  from api.tests.tenancy.conftest import make_company

  original = await insert_si(session, company, user.id, supplier_invoice_number="528285626420", arrival_number=4, status="credited")
  credit = await insert_si(session, company, user.id, is_credit_note=True, credited_invoice_id=original, status="credited", supplier_invoice_number="K-1")
  res = await client.get(f"/supplier-invoices/{credit}")
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["credited_original"] == {"id": original, "supplier_invoice_number": "528285626420", "arrival_number": 4}
  assert data["items"] == []
  assert data["payments"] == []
  # Company-scoped: another company's invoice is never hydrated.
  other = await make_company(session, user, name="Annat AB", active=False)
  foreign = await insert_si(session, other, user.id, supplier_invoice_number="FOREIGN", status="credited")
  credit2 = await insert_si(
    session, company, user.id, is_credit_note=True, credited_invoice_id=foreign, status="credited", supplier_invoice_number="K-2", invoice_date=date(2024, 6, 2)
  )
  res = await client.get(f"/supplier-invoices/{credit2}")
  assert res.json()["data"]["credited_original"] is None


async def test_get_leaves_credited_original_null_on_an_ordinary_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id)
  res = await client.get(f"/supplier-invoices/{invoice}")
  assert res.status_code == 200
  assert res.json()["data"]["credited_original"] is None
  assert res.json()["data"]["supplier"]["id"]
