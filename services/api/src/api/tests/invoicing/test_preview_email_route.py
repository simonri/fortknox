"""Port of src/app/api/invoices/preview-email/__tests__/route.test.ts (7; the it.each runs as three cases):
POST /invoices/preview-email.

The TS mocked resolveInvoiceSender (its own tests live with the mailer) and queued the company_settings and customer
reads; here the sender lookup is replaced the same way and the rows are inserted. The draft, the recipients and the
real invoice email template run as they are.
"""

import re
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.invoices import preview_endpoints
from api.mailer.invoice_sender import InvoiceSenderIdentity
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CUSTOMER_ID = UUID("6f1c2a3e-0000-4000-8000-000000000011")

DRAFT: dict[str, Any] = {
  "customer_id": str(CUSTOMER_ID),
  "invoice_number": "1043",
  "invoice_date": "2026-10-02",
  "due_date": "2026-11-01",
  "currency": "SEK",
  "items": [{"description": "Workshop", "quantity": 1, "unit": "st", "unit_price": 8000, "vat_rate": 25}],
}


class Sender:
  def __init__(self) -> None:
    self.identity: InvoiceSenderIdentity | None = None


@pytest_asyncio.fixture
async def sender(monkeypatch: pytest.MonkeyPatch) -> Sender:
  s = Sender()

  async def resolve(session: Any, company_id: Any, company_name: Any) -> InvoiceSenderIdentity | None:
    return s.identity

  monkeypatch.setattr(preview_endpoints, "resolve_invoice_sender", resolve)
  return s


async def seed(
  session: AsyncSession, company: UUID, user: User, *, reply_to: str | None = "anna@ekholm.test", customer: bool = True, **customer_cols: Any
) -> None:
  await upsert_settings(
    session,
    company,
    user.id,
    company_name="Ekholm Konsult AB",
    bankgiro="5050-1055",
    invoice_email_cc_addresses=["arkiv@ekholm.test"],
    invoice_email_reply_to=reply_to,
    vat_registered=True,
    vat_number="SE556012579001",
  )
  if customer:
    values = {
      "id": CUSTOMER_ID,
      "customer_type": "swedish_business",
      "contact_person": "Karin Ek",
      "email": "faktura@nordljus.test",
      "invoice_email_cc_addresses": ["ekonomi@nordljus.test"],
      "country": "SE",
      **customer_cols,
    }
    await insert_customer(session, company, user.id, "Nordljus Arkitekter AB", **values)


async def preview(client: httpx.AsyncClient, body: Any) -> httpx.Response:
  return await client.post("/invoices/preview-email", json=body)


async def test_returns_401_when_the_caller_is_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", "/invoices/preview-email", json=DRAFT)).status_code == 401


@pytest.mark.parametrize(
  "body",
  [
    pytest.param({**DRAFT, "email_subject": "x" * 201}, id="a subject over 200 characters"),
    pytest.param({**DRAFT, "email_body": "x" * 5001}, id="a message over 5000 characters"),
    pytest.param({**DRAFT, "items": [{**DRAFT["items"][0], "unit_price": "8000"}]}, id="a malformed row"),
  ],
)
async def test_returns_400_before_reading_anything(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
  calls: list[Any] = []

  async def build(*args: Any, **kwargs: Any) -> Any:
    calls.append(kwargs)
    raise AssertionError("the draft must not be read")

  monkeypatch.setattr(preview_endpoints, "build_invoice_preview_draft", build)
  res = await preview(client, body)
  assert res.status_code == 400
  assert res.headers["cache-control"] == "private, no-store"
  assert calls == []


async def test_returns_404_when_the_customer_does_not_exist(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sender: Sender
) -> None:
  await seed(session, company, user, customer=False)
  res = await preview(client, DRAFT)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_NOT_FOUND"


async def test_renders_the_email_the_draft_would_be_sent_with_texts_amount_and_recipients(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sender: Sender
) -> None:
  await seed(session, company, user)
  res = await preview(client, DRAFT)
  assert res.status_code == 200, res.text
  assert res.headers["cache-control"] == "private, no-store"
  data = res.json()["data"]
  assert data["subject"] == "Faktura 1043 från Ekholm Konsult AB"
  assert "Hej Karin," in data["html"]
  assert "Tack för ditt förtroende! Bifogat hittar du din faktura." in data["html"]
  # The same "Att betala" as the PDF preview: 8 000 + 25 % moms.
  assert re.search(r"10[\s  ]000,00 SEK", data["html"])
  assert "5050-1055" in data["html"]
  assert data["from"] == {"name": "Ekholm Konsult AB", "address": None}
  assert data["reply_to"] == "anna@ekholm.test"
  assert data["to"] == ["faktura@nordljus.test"]
  assert data["cc"] == ["arkiv@ekholm.test", "ekonomi@nordljus.test"]
  assert data["missing"] == []
  # The texts to edit keep their placeholders: the send fills in the number it allocates.
  assert data["editable"] == {"subject": "Faktura {fakturanummer} från {företag}", "body": "Tack för ditt förtroende! Bifogat hittar du din faktura."}


async def test_uses_this_sends_own_subject_and_message_with_the_placeholders_filled_in(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sender: Sender
) -> None:
  await seed(session, company, user)
  res = await preview(client, {**DRAFT, "email_subject": "Faktura {fakturanummer}, {belopp}", "email_body": "Hej igen!\nHär är fakturan för workshopen <3"})
  assert res.status_code == 200, res.text
  data = res.json()["data"]
  assert re.fullmatch(r"Faktura 1043, 10[\s  ]000,00 SEK", data["subject"])
  # User text is escaped, and its line breaks kept.
  assert "Hej igen!<br>Här är fakturan för workshopen &lt;3" in data["html"]
  assert "Tack för ditt förtroende!" not in data["html"]
  assert data["editable"] == {"subject": "Faktura {fakturanummer}, {belopp}", "body": "Hej igen!\nHär är fakturan för workshopen <3"}


async def test_writes_in_the_customers_language(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sender: Sender) -> None:
  await seed(session, company, user, language="en")
  data = (await preview(client, DRAFT)).json()["data"]
  assert data["subject"] == "Invoice 1043 from Ekholm Konsult AB"
  assert "Hi Karin," in data["html"]


async def test_names_the_companys_own_sending_domain_as_the_sender(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sender: Sender
) -> None:
  await seed(session, company, user)
  sender.identity = InvoiceSenderIdentity(name="Ekholm Konsult", address="faktura@ekholm.test")
  data = (await preview(client, DRAFT)).json()["data"]
  assert data["from"] == {"name": "Ekholm Konsult", "address": "faktura@ekholm.test"}


async def test_previews_a_draft_without_a_customer_no_recipient_and_the_customer_reported_missing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sender: Sender
) -> None:
  await seed(session, company, user, reply_to=None, customer=False)
  res = await preview(client, {**DRAFT, "customer_id": None})
  assert res.status_code == 200, res.text
  data = res.json()["data"]
  assert data["to"] == []
  assert data["cc"] == ["arkiv@ekholm.test"]
  assert data["missing"] == ["customer"]
  # No configured reply address: the sending user's.
  assert data["reply_to"] == user.email
