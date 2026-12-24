"""Port of src/app/api/transactions/[id]/underlag/__tests__/route.test.ts (7): GET /transactions/{id}/underlag.

The queued transaction, inbox item and document rows are inserted rows.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_inbox_item, insert_transaction, replica
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def document(session: AsyncSession, company: UUID, user: User, *, file_name: str, mime_type: str, extracted_data: Any = None) -> UUID:
  doc_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, extracted_data)
      VALUES (:id, :u, :c, :path, :name, 1024, :mime, :sha, CAST(:extracted AS jsonb))
    """),
    {
      "id": doc_id,
      "u": user.id,
      "c": company,
      "path": f"documents/{user.id}/{doc_id}",
      "name": file_name,
      "mime": mime_type,
      "sha": "b" * 64,
      "extracted": None if extracted_data is None else json.dumps(extracted_data),
    },
  )
  return doc_id


async def inbox_item(session: AsyncSession, company: UUID, user: User, tx_id: UUID, document_id: UUID, *, extracted_data: Any, kind_hint: str | None) -> UUID:
  return await insert_inbox_item(
    session,
    company,
    user.id,
    matched_transaction_id=tx_id,
    document_id=document_id,
    extracted_data=None if extracted_data is None else json.dumps(extracted_data),
    kind_hint=kind_hint,
  )


class TestUnderlag:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/transactions/tx-1/underlag")).status_code == 401

  async def test_returns_404_when_the_transaction_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(f"/transactions/{uuid4()}/underlag")).status_code == 404

  async def test_returns_the_pinned_document_first_with_the_matched_items_facts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    pinned = await document(session, company, user, file_name="kvitto.pdf", mime_type="application/pdf")
    matched = await document(session, company, user, file_name="a.pdf", mime_type="application/pdf")
    t = await insert_transaction(session, company, user.id, document_id=pinned)
    item = await inbox_item(
      session, company, user, t, matched, extracted_data={"supplier": {"name": "Vercel Inc."}, "totals": {"vatAmount": 246.19}}, kind_hint=None
    )
    res = await client.get(f"/transactions/{t}/underlag")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["source"] == "pinned"
    assert data["document"]["id"] == str(pinned)
    assert data["inbox_item_id"] == str(item)
    assert data["facts"]["vat_amount"] == 246.19
    assert data["facts"]["supplier"] == "Vercel Inc."

  async def test_falls_back_to_the_matched_inbox_document_and_says_so(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    matched = await document(session, company, user, file_name="a.jpg", mime_type="image/jpeg")
    t = await insert_transaction(session, company, user.id)
    await inbox_item(session, company, user, t, matched, extracted_data=None, kind_hint="receipt")
    res = await client.get(f"/transactions/{t}/underlag")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["source"] == "matched"
    assert data["document"]["id"] == str(matched)
    assert data["facts"] is None

  async def test_reads_a_pinned_documents_own_extraction_when_no_inbox_item_carries_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Attached from the drawer: the document never went through the inbox.
    pinned = await document(
      session,
      company,
      user,
      file_name="faktura.pdf",
      mime_type="application/pdf",
      extracted_data={"supplier": {"name": "Idrottsmassage"}, "totals": {"vatAmount": 200}, "vatBreakdown": [{"rate": 25, "base": 800, "amount": 200}]},
    )
    t = await insert_transaction(session, company, user.id, document_id=pinned)
    res = await client.get(f"/transactions/{t}/underlag")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["source"] == "pinned"
    assert data["document"] == {"id": str(pinned), "file_name": "faktura.pdf", "mime_type": "application/pdf"}
    assert data["facts"]["vat_amount"] == 200
    assert data["facts"]["vat_rate"] == 25
    assert data["facts"]["supplier"] == "Idrottsmassage"

  async def test_says_nothing_when_there_is_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id)
    res = await client.get(f"/transactions/{t}/underlag")
    assert res.status_code == 200
    assert res.json()["data"] == {
      "source": None,
      "document": None,
      "inbox_item_id": None,
      "facts": None,
      "row": {"date": "2026-03-01", "text": "Kortköp", "amount": -100, "currency": "SEK"},
    }

  async def test_answers_the_bank_row_itself_named_by_its_counterparty_else_by_its_title(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The review of a samlingsverifikat holds only the ids of its rows (crm#1977). A NULL currency is the legacy spelling
    # of the default.
    day = date(2026, 11, 3)
    async with replica(session):
      named = await insert_transaction(session, company, user.id, tx_date=day, description="Kortköp 8823", merchant_name="Pressbyrån", amount=-49)
      titled = await insert_transaction(session, company, user.id, tx_date=day, description="Kortköp 8823", amount=Decimal("120.5"), currency="EUR")
    await session.execute(text("UPDATE transactions SET currency = NULL WHERE id = :id"), {"id": named})
    rows = [(await client.get(f"/transactions/{t}/underlag")).json()["data"]["row"] for t in (named, titled)]
    assert rows == [
      {"date": "2026-11-03", "text": "Pressbyrån", "amount": -49, "currency": "SEK"},
      {"date": "2026-11-03", "text": "Kortköp 8823", "amount": 120.5, "currency": "EUR"},
    ]
