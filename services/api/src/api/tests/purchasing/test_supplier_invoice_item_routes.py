"""Port of src/app/api/supplier-invoices/[id]/__tests__/route.test.ts (20): DELETE and GET /supplier-invoices/{id}.

The TS queued the existence fetch and the payment, schedule and batch lookups; here they are rows, and a lookup that
errored (a PostgREST error without a code) is a failing statement the case patches into manage.attempt. "Only the existence fetch
ran, no item deletion" becomes: the invoice and its items are still there.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts.ops import DbResult
from api.models.user import User
from api.supplier_invoices import manage
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import replica
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import SELF_BILLED, insert_payment_order, insert_si, put, rows
from fastapi import FastAPI
from sqlalchemy import text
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


async def log_match(session: AsyncSession, company: UUID, user: User, invoice_id: str) -> None:
  tx = await put(
    session, "transactions", {"company_id": company, "user_id": user.id, "date": "2024-06-20", "description": "Rad", "amount": -100, "currency": "SEK"}
  )
  await put(session, "payment_match_log", {"user_id": user.id, "transaction_id": tx["id"], "supplier_invoice_id": invoice_id, "action": "auto_suggested"})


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


async def test_delete_refuses_an_invoice_the_payment_match_log_names_before_anything_is_deleted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue")
  await with_item(session, invoice)
  order = await insert_payment_order(session, company, user, invoice)
  # Most log rows carry no company_id: the lookup goes by the invoice alone.
  await log_match(session, company, user, invoice)
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_DELETE_HAS_MATCH_HISTORY"
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)
  assert await rows(session, "SELECT 1 FROM payment_orders WHERE id = :i", i=order)


async def test_delete_fails_closed_when_the_match_log_lookup_errors(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  failing_lookup(monkeypatch, "payment_match_log")
  invoice = await insert_si(session, company, user.id, status="overdue")
  assert (await client.delete(f"/supplier-invoices/{invoice}")).status_code == 500
  assert await exists(session, invoice)


async def test_delete_answers_a_log_row_written_after_the_check_with_the_same_refusal_the_invoice_whole(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue")
  await with_item(session, invoice)
  order = await insert_payment_order(session, company, user, invoice)
  real = manage.attempt

  async def attempt(session_: Any, sql: Any, params: Any = None) -> DbResult:
    result = await real(session_, sql, params)
    if "FROM payment_match_log" in str(sql):
      await log_match(session, company, user, invoice)
    return result

  monkeypatch.setattr(manage, "attempt", attempt)
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_DELETE_HAS_MATCH_HISTORY"
  assert await rows(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice)
  assert await rows(session, "SELECT 1 FROM payment_orders WHERE id = :i", i=order)


async def test_delete_refuses_an_issued_self_billing_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  """manage.ts (crm#1367), beyond the route file's cases."""
  await set_settings(session, company, accounting_method="accrual")
  invoice = await insert_si(session, company, user.id, **SELF_BILLED)
  res = await client.delete(f"/supplier-invoices/{invoice}")
  assert res.json()["error"]["code"] == "SI_DELETE_SELF_BILLED"
  assert await exists(session, invoice)


async def test_delete_takes_unsent_bank_payment_drafts_along_and_keeps_an_invoice_with_a_sent_one(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  """manage.ts, beyond the route file's cases."""
  drafted = await insert_si(session, company, user.id)
  await insert_payment_order(session, company, user, drafted)
  assert (await client.delete(f"/supplier-invoices/{drafted}")).status_code == 200
  assert await rows(session, "SELECT 1 FROM payment_orders WHERE supplier_invoice_id = :i", i=drafted) == []

  sent = await insert_si(session, company, user.id)
  order = await insert_payment_order(session, company, user, sent, status="submitted", provider="open_payments", submitted_at=datetime.now(UTC))
  res = await client.delete(f"/supplier-invoices/{sent}")
  assert res.json()["error"]["code"] == "SI_DELETE_HAS_BANK_PAYMENT"
  assert res.json()["error"]["details"]["paymentOrderId"] == str(order)
  assert await exists(session, sent)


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


async def test_get_names_the_inbox_item_a_credited_invoice_can_be_registered_again_from(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  original = await insert_si(session, company, user.id, status="credited")
  item = await put(session, "invoice_inbox_items", {"company_id": company, "user_id": user.id, "created_supplier_invoice_id": original})
  # No live credit note yet: the credit does not stand, so the underlag stays with the invoice.
  assert (await client.get(f"/supplier-invoices/{original}")).json()["data"]["register_again_inbox_item_id"] is None
  # Its credit stands: a live credit note, no verifikat needed (the original never reached the books).
  await insert_si(session, company, user.id, status="credited", is_credit_note=True, credited_invoice_id=original, supplier_invoice_number="KR-1")
  res = await client.get(f"/supplier-invoices/{original}")
  assert res.status_code == 200
  assert res.json()["data"]["register_again_inbox_item_id"] == str(item["id"])


async def test_get_names_none_for_a_credit_note_which_never_releases_its_document(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  note = await insert_si(session, company, user.id, status="credited", is_credit_note=True)
  await put(session, "invoice_inbox_items", {"company_id": company, "user_id": user.id, "created_supplier_invoice_id": note})
  assert (await client.get(f"/supplier-invoices/{note}")).json()["data"]["register_again_inbox_item_id"] is None


async def test_get_leaves_credited_original_null_on_an_ordinary_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id)
  res = await client.get(f"/supplier-invoices/{invoice}")
  assert res.status_code == 200
  assert res.json()["data"]["credited_original"] is None
  assert res.json()["data"]["supplier"]["id"]


async def linked_payment(session: AsyncSession, company: UUID, user: User, invoice_id: str, *, source_type: str = "manual", **columns: Any) -> str:
  """A payment row on a verifikat of `source_type`, with no bank row."""
  entry = await posted_entry(session, company, user)
  async with replica(session):
    await session.execute(text("UPDATE journal_entries SET source_type = :s WHERE id = :id"), {"s": source_type, "id": entry})
  row = {
    "user_id": user.id,
    "company_id": company,
    "supplier_invoice_id": invoice_id,
    "payment_date": date(2024, 6, 20),
    "amount": 100,
    "currency": "SEK",
    "journal_entry_id": str(entry),
    **columns,
  }
  return str((await put(session, "supplier_invoice_payments", row))["id"])


async def offered(client: httpx.AsyncClient, invoice_id: str) -> set[str]:
  payments = (await client.get(f"/supplier-invoices/{invoice_id}")).json()["data"]["payments"]
  return {p["id"] for p in payments if p.get("can_unlink_voucher")}


async def test_get_offers_koppla_bort_on_a_plain_link_to_an_existing_verifikat_only(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await insert_si(session, company, user.id, status="partially_paid", paid_amount=600, remaining_amount=11900)
  manual = await linked_payment(session, company, user, si)
  imported = await linked_payment(session, company, user, si, source_type="import")
  await linked_payment(session, company, user, si, source_type="supplier_invoice_paid")
  await linked_payment(session, company, user, si, source_type="expense_claim")
  await linked_payment(session, company, user, si, notes="settlement-evidence:1")
  await linked_payment(session, company, user, si, journal_entry_id=None)
  assert await offered(client, si) == {manual, imported}


async def test_get_offers_no_koppla_bort_on_an_invoice_that_is_not_paid_or_is_in_a_foreign_currency(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  credited = await insert_si(session, company, user.id, status="credited")
  await linked_payment(session, company, user, credited)
  foreign = await insert_si(session, company, user.id, status="paid", currency="EUR", remaining_amount=0, paid_amount=12500)
  await linked_payment(session, company, user, foreign)
  assert await offered(client, credited) == set()
  assert await offered(client, foreign) == set()
