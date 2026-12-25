"""Port of src/app/api/supplier-invoices/payment-batches/__tests__/route.test.ts (22): the payment-batch routes
(preview, create, list, get, file, cancel).

The TS queued the company, settings, invoice, active-batch and RPC results; here they are real rows (the batch
service's own test helpers: set_company, insert_invoice, insert_active_batch) and the create_supplier_payment_batch
RPC runs for real (purchasing.api.01 ports it), so the created batch is read back from the table."""

import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.test_payments_batch_service import insert_active_batch, insert_invoice, set_company
from api.tests.fixtures.pg import insert_cash_account
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from api.tests.purchasing.conftest import fetch_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UUID_B = "22222222-2222-4222-8222-222222222222"
BATCH_ID = "b1111111-1111-4111-8111-111111111111"
BASE = "/supplier-invoices/payment-batches"
BATCH_SERVICE = behind_pin("files", "src/lib/payments/batch-service.ts", "banking's batch service pays from the primary account and writes LB files")


async def insert_batch(session: AsyncSession, company: UUID, user: User, invoice_id: str | None = None, **overrides: Any) -> str:
  """batchRow (and its itemRow when an invoice is given): a created pain001 batch of 737.50."""
  values: dict[str, Any] = {"status": "created", "msg_id": "ACCOUNTED-5566778899-BB1111111", **overrides}
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batches (id, company_id, user_id, format, status, total_amount, item_count, msg_id, debtor_snapshot, created_at)
      VALUES (:id, :c, :u, 'pain001', :status, 737.5, 1, :msg_id,
              '{"name": "Testbolaget AB", "org_number": "556677-8899", "iban": "SE3550000000054910000003", "bic": "ESSESESS"}'::jsonb,
              '2026-08-10T12:00:00Z')
    """),
    {"id": BATCH_ID, "c": company, "u": user.id, **values},
  )
  if invoice_id is not None:
    await session.execute(
      text("""
        INSERT INTO supplier_payment_batch_items (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro,
                                                  payee_name, reference_type, reference)
        VALUES (:b, :c, :i, 737.5, '2026-08-15', 'bankgiro', '50501055', 'Derome Bygg & Industri AB', 'invoice_number', 'CD3014794407')
      """),
      {"b": BATCH_ID, "c": company, "i": invoice_id},
    )
  return BATCH_ID


# ── POST /payment-batches/preview ──────────────────────────────────────────────────────────────────────────────────


async def test_preview_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", f"{BASE}/preview", json={"format": "pain001", "ids": [UUID_B]})
  assert res.status_code == 401


async def test_preview_returns_400_on_an_invalid_body(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(f"{BASE}/preview", json={"ids": ["not-a-uuid"]})
  assert res.status_code == 400


async def test_preview_returns_the_eligible_and_excluded_lines(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await set_company(session, company)
  invoice_id = await insert_invoice(session, company, user.id)
  res = await client.post(f"{BASE}/preview", json={"format": "pain001", "ids": [invoice_id, UUID_B]})
  assert res.status_code == 200
  data = res.json()["data"]
  assert len(data["eligible"]) == 1
  assert data["excluded"] == [{"id": UUID_B, "reason": "not_found"}]
  assert data["total"] == 737.5
  assert data["debtor_ok"] is True


# ── POST /payment-batches ──────────────────────────────────────────────────────────────────────────────────────────


async def test_create_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", BASE, json={"format": "pain001", "items": [{"supplier_invoice_id": UUID_B}]})
  assert res.status_code == 401


async def test_create_returns_400_on_an_empty_item_list(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(BASE, json={"format": "pain001", "items": []})
  assert res.status_code == 400


async def test_create_creates_a_batch_and_returns_201(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await set_company(session, company)
  invoice_id = await insert_invoice(session, company, user.id)
  res = await client.post(BASE, json={"format": "pain001", "items": [{"supplier_invoice_id": invoice_id}]})
  assert res.status_code == 201
  data = res.json()["data"]
  assert data["item_count"] == 1
  assert data["total_amount"] == 737.5
  batch = await fetch_row(session, "supplier_payment_batches", data["id"])
  assert batch is not None
  assert batch["msg_id"] == data["msg_id"]
  assert batch["user_id"] == user.id
  items = (await session.execute(text("SELECT supplier_invoice_id::text FROM supplier_payment_batch_items WHERE batch_id = :b"), {"b": data["id"]})).all()
  assert [r[0] for r in items] == [invoice_id]


async def test_create_maps_an_ineligible_invoice_to_si_batch_ineligible_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await set_company(session, company)
  invoice_id = await insert_invoice(session, company, user.id, status="paid")
  res = await client.post(BASE, json={"format": "pain001", "items": [{"supplier_invoice_id": invoice_id}]})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BATCH_INELIGIBLE_INVOICE"
  assert res.json()["error"]["details"]["invoices"] == [{"id": invoice_id, "reason": "not_payable"}]


async def test_create_maps_an_active_batch_collision_to_si_batch_duplicate_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await set_company(session, company)
  invoice_id = await insert_invoice(session, company, user.id)
  await insert_active_batch(session, company, user.id, invoice_id)
  res = await client.post(BASE, json={"format": "pain001", "items": [{"supplier_invoice_id": invoice_id}]})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_BATCH_DUPLICATE_INVOICE"


@BATCH_SERVICE
async def test_create_maps_missing_debtor_details_to_si_batch_debtor_incomplete_naming_the_paying_account(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  """crm#1483: the primary has no IBAN and the company has another account, so the settings IBAN (what invoices print) is
  not borrowed."""
  await set_company(session, company)
  primary = await insert_cash_account(session, company, "1930")
  savings = await insert_cash_account(session, company, "1931")
  await session.execute(
    text("UPDATE cash_accounts SET name = 'Företagskonto', is_primary = true, iban = NULL, payee_iban = NULL WHERE id = :id"), {"id": primary}
  )
  await session.execute(
    text("UPDATE cash_accounts SET name = 'Sparkonto', is_primary = false, payee_iban = 'SE3550000000054910000003' WHERE id = :id"), {"id": savings}
  )
  invoice_id = await insert_invoice(session, company, user.id)
  res = await client.post(BASE, json={"format": "pain001", "items": [{"supplier_invoice_id": invoice_id}]})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_BATCH_DEBTOR_INCOMPLETE"
  assert error["details"]["missing"] == "iban"
  assert error["details"]["account"] == {"cash_account_id": str(primary), "name": "Företagskonto", "ledger_account": "1930", "iban_last4": None}
  assert error["message"] == (
    "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
  )


# ── GET /payment-batches ───────────────────────────────────────────────────────────────────────────────────────────


async def test_list_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", BASE)).status_code == 401


async def test_list_returns_batches_with_derived_settled_count_and_member_invoice_ids(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  invoice_id = await insert_invoice(session, company, user.id, remaining_amount=0, status="paid")
  await insert_batch(session, company, user, invoice_id)
  res = await client.get(BASE, params={"status": "created"})
  assert res.status_code == 200
  data = res.json()["data"]
  assert len(data) == 1
  assert data[0]["id"] == BATCH_ID
  assert data[0]["settled_count"] == 1
  assert data[0]["supplier_invoice_ids"] == [invoice_id]


async def test_list_rejects_an_invalid_status_filter(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(BASE, params={"status": "nonsense"})
  assert res.status_code == 400


async def test_list_reports_the_total_and_pages_over_a_total_order_so_the_list_can_offer_older_files(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  invoice_id = await insert_invoice(session, company, user.id)
  # Created in the same instant (now() is the transaction's): the id decides.
  batches = sorted([await insert_active_batch(session, company, user.id, invoice_id) for _ in range(5)], reverse=True)
  await insert_batch(session, company, user, status="cancelled")
  pages = [(await client.get(BASE, params={"status": "created", "limit": "2", "offset": str(offset)})).json() for offset in (0, 2, 4)]
  assert [page["count"] for page in pages] == [5, 5, 5]
  assert [b["id"] for page in pages for b in page["data"]] == batches
  assert (await client.get(BASE, params={"status": "all", "limit": "2"})).json()["count"] == 6


# ── GET /payment-batches/{id} ──────────────────────────────────────────────────────────────────────────────────────


async def test_get_returns_404_for_an_unknown_batch(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(f"{BASE}/{BATCH_ID}")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_BATCH_NOT_FOUND"


async def test_get_returns_the_batch_with_items_and_live_invoice_state(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice_id = await insert_invoice(session, company, user.id)
  await session.execute(text("UPDATE supplier_invoices SET arrival_number = 12 WHERE id = :id"), {"id": invoice_id})
  await insert_batch(session, company, user, invoice_id)
  res = await client.get(f"{BASE}/{BATCH_ID}")
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["id"] == BATCH_ID
  assert len(data["items"]) == 1
  assert data["items"][0]["invoice"] == {
    "id": invoice_id,
    "status": "approved",
    "remaining_amount": 737.5,
    "supplier_invoice_number": "CD3014794407",
    "arrival_number": 12,
  }


# ── GET /payment-batches/{id}/file ─────────────────────────────────────────────────────────────────────────────────


async def test_file_returns_404_for_an_unknown_batch(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(f"{BASE}/{BATCH_ID}/file")
  assert res.status_code == 404


async def test_file_returns_409_for_a_cancelled_batch(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_batch(session, company, user, status="cancelled")
  res = await client.get(f"{BASE}/{BATCH_ID}/file")
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_BATCH_CANCELLED"


async def test_file_serves_the_xml_attachment_and_stamps_the_download(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice_id = await insert_invoice(session, company, user.id)
  await insert_batch(session, company, user, invoice_id)
  res = await client.get(f"{BASE}/{BATCH_ID}/file")
  assert res.status_code == 200
  assert res.headers["content-type"] == "application/xml; charset=utf-8"
  assert res.headers["content-disposition"] == ("attachment; filename=\"betalfil_20260810_b1111111.xml\"; filename*=UTF-8''betalfil_20260810_b1111111.xml")
  assert "<MsgId>ACCOUNTED-5566778899-BB1111111</MsgId>" in res.text
  assert "<MmbId>9900</MmbId>" in res.text
  stamped = await fetch_row(session, "supplier_payment_batches", BATCH_ID)
  assert stamped is not None
  assert stamped["download_count"] == 1
  assert stamped["file_generated_at"] is not None


@BATCH_SERVICE
async def test_file_serves_a_svea_bank_batch_as_the_lb_file_in_iso_8859_1_bytes(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  """crm#1424"""
  invoice_id = await insert_invoice(session, company, user.id)
  await insert_batch(session, company, user, invoice_id)
  debtor = {"name": "Testbolaget AB", "org_number": "556677-8899", "iban": "SE4496600000000012345678", "bic": "SVEASESS", "bankgiro": "9912346"}
  async with replica(session):
    await session.execute(
      text("UPDATE supplier_payment_batches SET format = 'bg_lb', debtor_snapshot = CAST(:d AS jsonb) WHERE id = :id"),
      {"d": json.dumps(debtor), "id": BATCH_ID},
    )
    await session.execute(text("UPDATE supplier_payment_batch_items SET payee_name = 'Åkeri Öst AB' WHERE batch_id = :id"), {"id": BATCH_ID})
  res = await client.get(f"{BASE}/{BATCH_ID}/file")
  assert res.status_code == 200
  assert res.headers["content-type"] == "text/plain; charset=iso-8859-1"
  assert 'filename="betalfil_20260810_b1111111.txt"' in res.headers["content-disposition"]
  records = [line for line in res.content.decode("latin-1").split("\r\n") if line]
  assert [line[:2] for line in records] == ["11", "14", "29"]
  assert {len(line) for line in records} == {80}
  # Å as the single ISO 8859-1 byte 0xC5, not UTF-8's two.
  assert b"\xc5" in res.content
  assert "Å".encode() not in res.content


# ── POST /payment-batches/{id}/cancel ──────────────────────────────────────────────────────────────────────────────


async def test_cancel_cancels_an_active_batch(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_batch(session, company, user)
  res = await client.post(f"{BASE}/{BATCH_ID}/cancel")
  assert res.status_code == 200
  assert res.json()["data"]["status"] == "cancelled"
  assert res.json()["data"]["id"] == BATCH_ID


async def test_cancel_returns_already_cancelled_when_the_cas_update_matches_nothing_but_the_batch_exists(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_batch(session, company, user, status="cancelled")
  res = await client.post(f"{BASE}/{BATCH_ID}/cancel")
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_BATCH_ALREADY_CANCELLED"


async def test_cancel_returns_404_when_the_batch_does_not_exist_at_all(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(f"{BASE}/{BATCH_ID}/cancel")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_BATCH_NOT_FOUND"
