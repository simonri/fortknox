"""Port of src/app/api/invoices/[id]/deliveries/__tests__/route.test.ts (6, it.each of 4 counted once): GET
/invoices/{id}/deliveries.

The list_invoice_delivery_summaries RPC is ported (api.invoices.delivery_summaries) and reads delivery rows the
test inserts. The minimization case feeds the route a summary row widened past what the RPC returns (BCC, raw
addresses, message content), as the TS's mock did: the route's own masking is the defense in depth under test, and
the database's CHECKs would refuse such a row.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import endpoints
from api.models.user import User
from api.tests.invoicing.conftest import insert_document, insert_invoice
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")


async def insert_sent_delivery(session: AsyncSession, company: UUID, user_id: UUID, *, detail: str | None, provider_status: str = "bounced") -> None:
  document = await insert_document(session, company, user_id)
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html, provider,
                                      document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at,
                                      provider_status, provider_status_at, provider_status_detail, created_at)
      VALUES (:c, :u, :i, 'email', 'sent', ARRAY['customer@example.com'], 'Faktura F-1001', 'Hej', '<p>Hej</p>', 'resend', :d,
              'faktura-f-1001.pdf', 'application/pdf', :sha, :sent, :ps, :psa, :detail, :created)
    """),
    {
      "c": company,
      "u": user_id,
      "i": INVOICE_ID,
      "d": document,
      "sha": "c" * 64,
      "sent": datetime(2026, 7, 22, 10, 30, tzinfo=UTC),
      "ps": provider_status,
      "psa": datetime(2026, 7, 22, 10, 31, tzinfo=UTC),
      "detail": detail,
      "created": datetime(2026, 7, 22, 10, 29, 59, tzinfo=UTC),
    },
  )


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "GET", "/invoices/invoice-1/deliveries")).status_code == 401


async def test_returns_400_when_the_invoice_id_is_invalid(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.get("/invoices/not-a-uuid/deliveries")).status_code == 400


async def test_returns_404_when_the_invoice_is_outside_the_active_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  other = await make_company(session, user, name="Other AB", active=False)
  await insert_invoice(session, other, user.id, id=INVOICE_ID, status="sent", invoice_number="F1001")
  assert (await client.get(f"/invoices/{INVOICE_ID}/deliveries")).status_code == 404


async def test_returns_minimized_delivery_evidence_for_the_active_company(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F1001")
  delivery = {
    "id": "delivery-1",
    "channel": "email",
    "status": "sent",
    "to_addresses": ["customer@example.com"],
    "cc_addresses": ["accounts@example.com"],
    "bcc_addresses": ["archive@example.com"],
    "reply_to": "sender@example.com",
    "from_name": "Example AB",
    "subject": "Faktura F-1001",
    "body_text": "Hej! Här kommer fakturan.",
    "provider": "resend",
    "provider_message_id": "provider-1",
    "provider_status": "delivered",
    "provider_status_at": "2026-07-22T10:30:04.000Z",
    "provider_status_detail": None,
    "provider_recipient_statuses": {
      "to:1": {"status": "delivered", "status_at": "2026-07-22T10:30:04.000Z"},
      "cc:1": {"status": "delivered", "status_at": "2026-07-22T10:30:04.000Z"},
      "bcc:1": {"status": "bounced", "status_at": "2026-07-22T10:30:04.000Z"},
      "customer@example.com": {"status": "bounced", "status_at": "2026-07-22T10:30:04.000Z"},
    },
    "error_code": None,
    "document_attachment_id": "document-1",
    "attachment_filename": "faktura-f-1001.pdf",
    "attachment_content_type": "application/pdf",
    "attachment_sha256": "abc123",
    "sent_at": "2026-07-22T10:30:00.000Z",
    "failed_at": None,
    "created_at": "2026-07-22T10:29:59.000Z",
  }
  calls: list[tuple[Any, ...]] = []

  async def widened(session: AsyncSession, company_id: Any, invoice_id: Any) -> list[dict[str, Any]]:
    calls.append((company_id, invoice_id))
    return [delivery]

  monkeypatch.setattr(endpoints, "list_invoice_delivery_summaries", widened)
  res = await client.get(f"/invoices/{INVOICE_ID}/deliveries")
  assert res.status_code == 200
  body = res.json()
  assert body["data"] == [
    {
      "id": "delivery-1",
      "channel": "email",
      "status": "sent",
      "to_addresses": ["***@example.com"],
      "cc_addresses": ["***@example.com"],
      "provider": "resend",
      "provider_status": "delivered",
      "provider_status_at": "2026-07-22T10:30:04.000Z",
      "provider_status_detail": None,
      "provider_recipient_statuses": {
        "to:1": {"status": "delivered", "status_at": "2026-07-22T10:30:04.000Z"},
        "cc:1": {"status": "delivered", "status_at": "2026-07-22T10:30:04.000Z"},
      },
      "error_code": None,
      "document_attachment_id": "document-1",
      "attachment_filename": "faktura-f-1001.pdf",
      "sent_at": "2026-07-22T10:30:00.000Z",
      "failed_at": None,
      "created_at": "2026-07-22T10:29:59.000Z",
    }
  ]
  for hidden in (
    "bcc_addresses",
    "reply_to",
    "from_name",
    "subject",
    "body_text",
    "body_html",
    "provider_message_id",
    "attachment_content_type",
    "attachment_sha256",
  ):
    assert hidden not in body["data"][0]
  assert "customer@example.com" not in res.text
  assert "bcc:1" not in res.text
  assert res.headers["Cache-Control"] == "private, no-store"
  assert calls == [(company, str(INVOICE_ID))]


async def test_masks_recipient_addresses_quoted_inside_the_provider_reason_text(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F1001")
  await insert_sent_delivery(session, company, user.id, detail="550 5.1.1 <customer@example.com>: Recipient address rejected Permanent/General")
  res = await client.get(f"/invoices/{INVOICE_ID}/deliveries")
  data = res.json()["data"]
  assert data[0]["provider_status"] == "bounced"
  assert data[0]["provider_status_detail"] == "550 5.1.1 <***@example.com>: Recipient address rejected Permanent/General"
  # The RPC's own masking ran too: the recipients come back as their domain.
  assert data[0]["to_addresses"] == ["***@example.com"]


# An ASCII allow-list stops at the first character it cannot spell and leaks the head of the address ("anna.bergstr"
# out of anna.bergström@). Each of these forms is a real local part a provider can quote back at us.
@pytest.mark.parametrize(
  ("label", "detail", "expected"),
  [
    ("non-ASCII local part", "anna.bergström@example.se avvisad", "***@example.se avvisad"),
    ("quoted local part", '"anna berg"@example.com bounced', "***@example.com bounced"),
    ("apostrophe in local part", "o'brien@example.se hard bounce", "***@example.se hard bounce"),
    ("several addresses in one reason", "delivered to anna@example.se but not bob@example.com", "delivered to ***@example.se but not ***@example.com"),
  ],
)
async def test_masks_the_local_part_form_in_the_provider_reason_text(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, label: str, detail: str, expected: str
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F1001")
  await insert_sent_delivery(session, company, user.id, detail=detail)
  res = await client.get(f"/invoices/{INVOICE_ID}/deliveries")
  data = res.json()["data"]
  assert data[0]["provider_status_detail"] == expected, label
  assert "anna" not in data[0]["provider_status_detail"]
