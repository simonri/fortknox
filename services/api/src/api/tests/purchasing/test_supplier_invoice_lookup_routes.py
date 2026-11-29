"""Ports of src/app/api/supplier-invoices/exists/__tests__/route.test.ts (7) and
lifecycle/__tests__/route.test.ts (4): GET /supplier-invoices/exists and GET /supplier-invoices/lifecycle.

The queued Supabase rows are real rows. The exists route's filter assertions (findCall on `.not('status', 'in',
'(credited,reversed)')` and `.eq('company_id', ...)`) become the rows those filters exclude: a credited invoice with
the same number (another company's invoice cannot name this company's supplier: the composite FK). A queued
`{ error }` is a column the statement names being gone (renamed inside the test's transaction)."""

from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier, insert_supplier_invoice
from api.tests.banking.test_payments_batch_service import insert_active_batch
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_UUID = "550e8400-e29b-41d4-a716-446655440000"


# ── GET /supplier-invoices/exists ──────────────────────────────────────────────────────────────────────────────────


async def test_exists_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "GET", "/supplier-invoices/exists", params={"supplier_id": VALID_UUID, "number": "F-2026-881"})
  assert res.status_code == 401
  assert res.json() == {"error": "Unauthorized"}


async def test_exists_returns_400_when_supplier_id_is_not_a_uuid(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": "not-a-uuid", "number": "F-2026-881"})
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_exists_returns_400_when_number_is_missing(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": VALID_UUID})
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_exists_returns_exists_false_when_no_matching_invoice(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": VALID_UUID, "number": "F-2026-881"})
  assert res.status_code == 200
  assert res.json()["data"] == {"exists": False}


async def test_exists_returns_exists_true_with_the_existing_invoice_details(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  supplier_id = await insert_supplier(session, company, user.id)
  invoice_id = await insert_supplier_invoice(session, company, user.id, supplier_id=supplier_id, status="approved", supplier_invoice_number="F-2026-881")
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": str(supplier_id), "number": "F-2026-881"})
  assert res.status_code == 200
  assert res.json()["data"] == {"exists": True, "existing": {"id": str(invoice_id), "supplier_invoice_number": "F-2026-881", "status": "approved"}}


async def test_exists_mirrors_the_partial_unique_index_predicate_excluding_credited_and_reversed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  supplier_id = await insert_supplier(session, company, user.id)
  await insert_supplier_invoice(session, company, user.id, supplier_id=supplier_id, status="credited", supplier_invoice_number="F-2026-881")
  await insert_supplier_invoice(session, company, user.id, supplier_id=supplier_id, status="reversed", supplier_invoice_number="F-2026-881")
  other = await make_company(session, user, name="Other AB", active=False)
  await insert_supplier_invoice(session, other, user.id, supplier_invoice_number="F-2026-881")
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": str(supplier_id), "number": "F-2026-881"})
  assert res.json()["data"] == {"exists": False}


async def test_exists_returns_500_on_database_error(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  await session.execute(text("ALTER TABLE supplier_invoices RENAME COLUMN supplier_invoice_number TO supplier_invoice_number_hidden"))
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": VALID_UUID, "number": "F-2026-881"})
  assert res.status_code == 500


# ── GET /supplier-invoices/lifecycle ───────────────────────────────────────────────────────────────────────────────


async def test_lifecycle_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", "/supplier-invoices/lifecycle")).status_code == 401


async def test_lifecycle_rejects_malformed_ids(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/lifecycle", params={"ids": "nope"})
  assert res.status_code == 400
  assert res.json() == {"error": "Ogiltiga id"}


async def _paid_by(session: AsyncSession, company: UUID, user: User, invoice_id: UUID, tx_date: str, *, signed_through: str | None) -> None:
  """A bank row on its own cash account paying the invoice, and (when given) an account sign-off through a date."""
  account = uuid4()
  await session.execute(
    text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled) VALUES (:id, :c, '1940', 'SEK', 'manual', true)"),
    {"id": account, "c": company},
  )
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, cash_account_id, date, description, amount, currency, supplier_invoice_id)
      VALUES (:id, :u, :c, :a, CAST(CAST(:d AS text) AS date), 'Betalning', -1000, 'SEK', :si)
    """),
    {"id": uuid4(), "u": user.id, "c": company, "a": account, "d": tx_date, "si": invoice_id},
  )
  if signed_through is not None:
    await session.execute(
      text("""
        INSERT INTO account_reconciliations (company_id, account_key, through_date, signed_by)
        VALUES (:c, :k, CAST(CAST(:t AS text) AS date), :u)
      """),
      {"c": company, "k": f"bank:{account}", "t": signed_through, "u": user.id},
    )


async def test_lifecycle_derives_the_stage_from_status_approval_open_batches_and_signoffs(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  a = await insert_supplier_invoice(session, company, user.id, status="registered")
  b = await insert_supplier_invoice(session, company, user.id, status="approved")
  c = await insert_supplier_invoice(session, company, user.id, status="paid", remaining_amount=0, paid_amount=1000)
  await session.execute(text("UPDATE supplier_invoices SET approved_at = '2026-09-05T08:00:00Z' WHERE id = :id"), {"id": b})
  batch_id = await insert_active_batch(session, company, user.id, str(b))
  # created_at is part of the immutable snapshot: set it with the immutability trigger off.
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE supplier_payment_batches SET created_at = '2026-09-06T09:00:00Z' WHERE id = :id"), {"id": batch_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  await _paid_by(session, company, user, c, "2026-08-28", signed_through="2026-08-31")

  res = await client.get("/supplier-invoices/lifecycle")
  assert res.status_code == 200
  stages = res.json()["data"]["stages"]
  assert stages[str(a)]["stage"] == "registered"
  assert stages[str(b)]["stage"] == "in_file"
  assert stages[str(b)]["batch"]["id"] == batch_id
  assert stages[str(b)]["batch"]["created_at"].startswith("2026-09-06T09:00:00")
  assert stages[str(c)]["stage"] == "reconciled"
  assert stages[str(c)]["paid"]["date"] == "2026-08-28"
  assert stages[str(c)]["reconciled_through"] == "2026-08-31"
  counts = res.json()["data"]["counts"]
  assert (counts["registered"], counts["in_file"], counts["reconciled"], counts["paid"]) == (1, 1, 1, 0)


async def test_lifecycle_a_paid_invoice_whose_bank_row_is_after_the_signoff_is_paid_not_reconciled(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  c = await insert_supplier_invoice(session, company, user.id, status="paid", remaining_amount=0, paid_amount=1000)
  await _paid_by(session, company, user, c, "2026-09-02", signed_through="2026-08-31")
  res = await client.get("/supplier-invoices/lifecycle", params={"ids": str(c)})
  assert res.json()["data"]["stages"][str(c)]["stage"] == "paid"
