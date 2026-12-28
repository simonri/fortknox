"""Port of src/app/api/invoices/[id]/peppol/__tests__/route.test.ts (18, the it.each's 2 rows counted once each):
GET and POST /invoices/{id}/peppol.

The TS queued the invoice and the company settings on the session client and the stage RPC's answer. Here the rows are
real (the invoice, its line and customer, the company settings), the BIS Billing generator is the port, and the
stage_peppol_delivery_as_actor RPC is peppol's stub, run as its SQL body (owner_fakes) while it is one. The two
SQLSTATE rows answer from the RPC directly, as the TS's queued error did.
"""

from datetime import date
from decimal import Decimal
from typing import Any, ClassVar
from uuid import UUID

import httpx
import pytest
from api.common.content_disposition import content_disposition_filename
from api.invoices import peppol_transport
from api.models.user import User
from api.parties.rpc import RpcError
from api.peppol import service as peppol_service
from api.settings import settings
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("11111111-1111-4111-8111-111111111111")
URL = f"/invoices/{INVOICE_ID}/peppol"


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")
  monkeypatch.setattr(peppol_transport, "_transports", {})


async def seed_invoice(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> None:
  """makeCompanySettings / makeCustomer / makeInvoice as the TS file configured them."""
  await upsert_settings(
    session,
    company,
    user.id,
    company_name="Säljare AB",
    entity_type="aktiebolag",
    org_number="556016-0680",
    vat_number="SE556016068001",
    bankgiro="991-2346",
    address_line1="Testgatan 1",
    postal_code="111 22",
    city="Stockholm",
    country="SE",
    vat_registered=True,
    f_skatt=True,
  )
  customer = await insert_customer(
    session,
    company,
    user.id,
    "Kund AB",
    customer_type="swedish_business",
    org_number="556677-8899",
    vat_number="SE556677889901",
    email="kontakt@test.se",
    address_line1="Storgatan 1",
    postal_code="111 22",
    city="Stockholm",
    country="SE",
  )
  await insert_invoice(
    session,
    company,
    user.id,
    id=INVOICE_ID,
    customer_id=customer,
    status=overrides.get("status", "sent"),
    invoice_number=overrides.get("invoice_number", "F-2026-42"),
    invoice_date=date(2026, 8, 13),
    due_date=date(2026, 9, 12),
    subtotal=Decimal(100),
    vat_amount=Decimal(25),
    total=Decimal(125),
    remaining_amount=Decimal(125),
    vat_treatment="standard_25",
    your_reference=overrides.get("your_reference", "KST-100"),
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, line_type, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'product', 'Rådgivning', 1, 'tim', 100, 100, 25, 25)
    """),
    {"i": INVOICE_ID},
  )


class TestGet:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_returns_400_for_an_invalid_invoice_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/invoices/not-a-uuid/peppol")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert res.headers["cache-control"] == "private, no-store"

  async def test_returns_404_when_the_invoice_does_not_exist_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_invoice(session, other, user.id, id=INVOICE_ID, status="sent", invoice_number="F-2026-42")
    res = await client.get(URL)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    assert res.headers["cache-control"] == "private, no-store"

  async def test_returns_a_standards_preflight_error_without_producing_partial_xml(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_invoice(session, company, user, your_reference=None)
    res = await client.get(URL)
    body = res.json()
    assert res.status_code == 400
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "BUYER_REFERENCE_REQUIRED" in [i["code"] for i in body["error"]["details"]["issues"]]
    assert res.headers["cache-control"] == "private, no-store"

  async def test_downloads_a_valid_peppol_bis_billing_xml_document(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_invoice(session, company, user)
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/xml; charset=utf-8"
    assert res.headers["cache-control"] == "private, no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert content_disposition_filename(res.headers["content-disposition"]) == "peppol-invoice-F-2026-42.xml"
    assert "<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>" in res.text
    assert '<cbc:PayableAmount currencyID="SEK">125.00</cbc:PayableAmount>' in res.text


async def deliveries(session: AsyncSession) -> int:
  return (await session.execute(text("SELECT count(*) FROM peppol_deliveries"))).scalar_one()


class TestGetPreview:
  """GET ?preview=1 (accounted#44)."""

  DRAFT: ClassVar[dict[str, Any]] = {"status": "draft", "invoice_number": None}
  PREVIEW: ClassVar[dict[str, str]] = {"preview": "1"}

  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", f"{URL}?preview=1")).status_code == 401

  async def test_returns_400_for_a_preview_value_it_does_not_know(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(URL, params={"preview": "yes"})
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (400, "VALIDATION_ERROR")
    assert list(error["details"]["fields"]) == ["preview"]
    assert res.headers["cache-control"] == "private, no-store"

  async def test_returns_404_when_the_invoice_does_not_exist_in_the_active_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(URL, params=self.PREVIEW)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")

  @pytest.mark.parametrize("query", [{}, {"preview": "0"}])
  async def test_still_refuses_a_draft_without_a_number_when_no_preview_is_asked_for(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, query: dict[str, str]
  ) -> None:
    await seed_invoice(session, company, user, **self.DRAFT)
    res = await client.get(URL, params=query)
    assert res.status_code == 400
    assert "INVOICE_NUMBER_REQUIRED" in [i["code"] for i in res.json()["error"]["details"]["issues"]]

  async def test_downloads_a_draft_as_a_marked_preview_with_a_placeholder_number_and_a_preview_file_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_invoice(session, company, user, **self.DRAFT)
    res = await client.get(URL, params=self.PREVIEW)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    assert content_disposition_filename(res.headers["content-disposition"]) == f"peppol-invoice-preview-{INVOICE_ID}.xml"
    for fragment in ("<!-- ACCOUNTED-PEPPOL-PREVIEW", "<cbc:ID>UTKAST-00000</cbc:ID>", "<cbc:PaymentID>000000</cbc:PaymentID>"):
      assert fragment in res.text
    # Reading a preview writes nothing.
    assert await deliveries(session) == 0

  async def test_answers_the_real_document_for_an_invoice_that_already_has_its_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_invoice(session, company, user)
    res = await client.get(URL, params=self.PREVIEW)
    assert res.status_code == 200
    assert content_disposition_filename(res.headers["content-disposition"]) == "peppol-invoice-F-2026-42.xml"
    assert "ACCOUNTED-PEPPOL-PREVIEW" not in res.text
    assert "<cbc:ID>F-2026-42</cbc:ID>" in res.text


class TestPost:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL)).status_code == 401

  async def test_returns_400_for_an_invalid_invoice_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices/not-a-uuid/peppol")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

  async def test_returns_404_when_the_invoice_does_not_exist_in_the_active_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(URL)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"

  async def test_stages_the_exact_xml_but_truthfully_reports_that_nothing_was_sent(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_fiscal_period(session, user.id, company)
    await seed_invoice(session, company, user)
    calls: list[dict[str, Any]] = []
    stage = peppol_service.stage_peppol_delivery_as_actor

    async def spy(session: AsyncSession, **kwargs: Any) -> Any:
      calls.append(kwargs)
      return await stage(session, **kwargs)

    monkeypatch.setattr(peppol_service, "stage_peppol_delivery_as_actor", spy)
    res = await client.post(URL)
    body = res.json()

    assert res.status_code == 201
    assert res.headers["cache-control"] == "private, no-store"
    assert body["data"]["status"] == "staged"
    assert body["data"]["network_submitted"] is False
    assert body["data"]["transport"] == {"available": False, "provider": None, "reason": "provider_selection_required"}
    [call] = calls
    assert (str(call["company_id"]), call["invoice_id"], call["recipient_scheme"], call["recipient_identifier"]) == (
      str(company),
      str(INVOICE_ID),
      "0007",
      "5566778899",
    )
    assert "<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>" in call["xml_payload"]
    assert len(call["xml_sha256"]) == 64 and call["xml_sha256"] == call["xml_sha256"].lower()
    assert call["actor_id"] == user.id
    staged = (await session.execute(text("SELECT xml_payload, xml_sha256 FROM peppol_deliveries WHERE id = :id"), {"id": body["data"]["id"]})).one()
    assert (staged.xml_payload, staged.xml_sha256) == (call["xml_payload"], body["data"]["xml_sha256"])

  async def test_never_stages_a_draft_preview_the_query_is_ignored_and_the_draft_refused(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_fiscal_period(session, user.id, company)
    await seed_invoice(session, company, user, status="draft", invoice_number=None)
    res = await client.post(URL, params={"preview": "1"})
    assert res.status_code == 400
    assert "INVOICE_NUMBER_REQUIRED" in [i["code"] for i in res.json()["error"]["details"]["issues"]]
    assert await deliveries(session) == 0

  @pytest.mark.parametrize(("code", "expected_status", "expected_code"), [("42501", 403, "FORBIDDEN"), ("P0002", 404, "NOT_FOUND")])
  async def test_preserves_staging_sqlstate_as_an_expected_api_response(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    expected_status: int,
    expected_code: str,
  ) -> None:
    await seed_invoice(session, company, user)

    async def rejected(session: AsyncSession, **kwargs: Any) -> Any:
      raise RpcError("staging rejected", code)

    monkeypatch.setattr(peppol_service, "stage_peppol_delivery_as_actor", rejected)
    res = await client.post(URL)
    body = res.json()
    assert res.status_code == expected_status
    assert body["error"]["code"] == expected_code
    assert body["error"]["details"]["pgCode"] == code

  async def test_names_the_missing_fiscal_year_when_the_stage_rpc_has_no_retention_basis_for_the_invoice_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_invoice(session, company, user)
    res = await client.post(URL)
    body = res.json()
    assert res.status_code == 422
    assert body["error"]["code"] == "PEPPOL_FISCAL_PERIOD_MISSING"
    assert body["error"]["details"]["invoice_date"] == "2026-08-13"
