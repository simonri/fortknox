"""Port of src/app/api/invoices/[id]/peppol/deliveries/__tests__/route.test.ts (4): GET
/invoices/{id}/peppol/deliveries.

The TS queued the invoice read on the session client and the delivery rows on the service client. Here the rows are
inserted and read by the ported service (api.invoices.peppol_send_service); no transport is registered and
PEPPOL_TRANSPORT_PROVIDER is unset, as the TS's beforeEach deleted it.
"""

from uuid import UUID

import httpx
import pytest
from api.invoices import peppol_transport
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("11111111-1111-4111-8111-111111111111")
DELIVERY_ID = UUID("22222222-2222-4222-8222-222222222222")


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")
  monkeypatch.setattr(peppol_transport, "_transports", {})


async def test_returns_401_when_the_caller_is_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "GET", f"/invoices/{INVOICE_ID}/peppol/deliveries")).status_code == 401


async def test_returns_400_for_an_invalid_invoice_id(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/invoices/not-a-uuid/peppol/deliveries")
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_returns_404_for_an_invoice_outside_the_active_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  other = await make_company(session, user, name="Other AB", active=False)
  await insert_invoice(session, other, user.id, id=INVOICE_ID, status="sent", invoice_number="F1001")
  res = await client.get(f"/invoices/{INVOICE_ID}/peppol/deliveries")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"


async def test_returns_minimized_delivery_status_and_a_truthful_transport_gate(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_fiscal_period(session, user.id, company)
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F1001")
  await session.execute(
    text("""
      INSERT INTO peppol_deliveries (id, company_id, user_id, invoice_id, recipient_scheme, recipient_identifier, customization_id, profile_id,
                                     filename, xml_payload, xml_sha256, provider, status, retention_expires_at)
      VALUES (:id, :c, :u, :i, '0007', '5560000000', 'urn:cen.eu:en16931:2017', 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0',
              'invoice.xml', '<Invoice/>', encode(sha256(convert_to('<Invoice/>', 'UTF8')), 'hex'), 'storecove', 'transport_succeeded',
              (SELECT p.retention_expires_at FROM fiscal_periods p WHERE p.company_id = :c ORDER BY p.period_end DESC LIMIT 1))
    """),
    {"id": DELIVERY_ID, "c": company, "u": user.id, "i": INVOICE_ID},
  )

  res = await client.get(f"/invoices/{INVOICE_ID}/peppol/deliveries")
  body = res.json()

  assert res.status_code == 200
  assert res.headers["cache-control"] == "private, no-store"
  assert len(body["data"]) == 1
  assert body["data"][0]["status"] == "transport_succeeded"
  assert body["data"][0]["provider"] == "storecove"
  assert "xml_payload" not in body["data"][0]
  assert body["transport"] == {"available": False, "provider": None, "reason": "provider_selection_required"}
  assert body["access"]["status"] == "none"
