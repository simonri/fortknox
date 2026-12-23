"""Port of src/app/api/invoices/[id]/pdf/__tests__/route.test.ts (18 cases, the it.each counted once):
GET /invoices/{id}/pdf.

The TS queued the invoice (with customer and items) and the company settings on the session client and mocked
react-pdf. Here the rows are real and the template is replaced by `render_spy` (its props recorded, `pdf-bytes`
returned); the template's own output is pinned by the text parity of tests/parity/invoicing.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.content_disposition import content_disposition_filename
from api.models.user import User
from api.tests.invoicing.conftest import RenderSpy, insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("21111111-1111-4111-8111-111111111111")
URL = f"/invoices/{INVOICE_ID}/pdf"
FILENAME = "Exempelbolaget Sverige x Kund ÅÄÖ AB Faktura nr 2621 20260721.pdf"


async def seed(session: AsyncSession, company: UUID, user: User, *, settings: dict[str, Any] | None = None, **invoice: Any) -> None:
  """makeCompanySettings({company_name: 'Exempelbolaget Sverige', bankgiro: '123-4567'}), makeCustomer({name: 'Kund ÅÄÖ AB'}) and
  makeInvoice({invoice_number: '2621', invoice_date: '2026-07-21', items: []})."""
  await upsert_settings(session, company, user.id, **{"company_name": "Exempelbolaget Sverige", "bankgiro": "123-4567", **(settings or {})})
  customer_id = invoice.pop("customer_id", ...)
  if customer_id is ...:
    customer_id = await insert_customer(session, company, user.id, "Kund ÅÄÖ AB")
  await insert_invoice(
    session,
    company,
    user.id,
    id=INVOICE_ID,
    customer_id=customer_id,
    **{"status": "sent", "invoice_number": "2621", "invoice_date": date(2026, 7, 21), **invoice},
  )


class TestGetPdf:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_returns_404_when_the_invoice_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/invoices/missing/pdf")
    assert res.status_code == 404
    assert res.headers["cache-control"] == "private, no-store"

  async def test_returns_a_descriptive_utf8_filename_for_the_pdf_download(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.content == b"pdf-bytes"
    assert content_disposition_filename(res.headers["content-disposition"]) == FILENAME
    assert res.headers["cache-control"] == "private, no-store"

  async def test_forces_a_download_by_default(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    await seed(session, company, user)
    res = await client.get(URL)
    assert res.headers["content-disposition"].startswith("attachment;")

  async def test_serves_the_pdf_inline_on_disposition_inline(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await client.get(URL, params={"disposition": "inline"})
    assert res.status_code == 200
    assert res.headers["content-disposition"].startswith("inline;")
    # The filename still travels with it, so the browser viewer's own save action names the file the same.
    assert content_disposition_filename(res.headers["content-disposition"]) == FILENAME
    assert res.headers["x-content-type-options"] == "nosniff"

  async def test_keeps_the_download_behaviour_for_an_unknown_disposition_value(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await client.get(URL, params={"disposition": "evil"})
    assert res.headers["content-disposition"].startswith("attachment;")

  async def test_returns_400_before_rendering_when_a_foreign_payment_account_is_missing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, settings={"invoice_payment_accounts": "{}"}, currency="EUR")
    res = await client.get(URL)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING"
    assert res.headers["cache-control"] == "private, no-store"
    assert render_spy.calls == []


class TestProbe:
  async def test_answers_204_without_rendering_when_the_pdf_would_be_served(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await client.get(URL, params={"disposition": "inline", "probe": "1"})
    assert res.status_code == 204
    assert res.headers["cache-control"] == "private, no-store"
    assert render_spy.calls == []

  async def test_returns_the_same_refusal_envelope_the_render_would(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, settings={"invoice_payment_accounts": "{}"}, currency="EUR")
    res = await client.get(URL, params={"disposition": "inline", "probe": "1"})
    body = res.json()
    assert res.status_code == 400
    assert body["error"]["code"] == "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING"
    assert body["error"]["details"]["currency"] == "EUR"
    assert render_spy.calls == []

  async def test_refuses_an_invoice_whose_customer_was_deleted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, status="draft", customer_id=None)
    res = await client.get(URL, params={"disposition": "inline", "probe": "1"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_MISSING"
    assert res.headers["cache-control"] == "private, no-store"
    assert render_spy.calls == []

  async def test_ignores_any_other_probe_value_and_renders(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await client.get(URL, params={"probe": "yes"})
    assert res.status_code == 200
    assert len(render_spy.calls) == 1


PAID = {"status": "paid", "paid_amount": 12500, "remaining_amount": 0, "paid_at": datetime(2026, 8, 17, 12, tzinfo=UTC)}


class TestPaidVariant:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL, params={"variant": "paid"})).status_code == 401

  async def test_returns_404_when_the_invoice_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/invoices/missing/pdf", params={"variant": "paid"})
    assert res.status_code == 404

  @pytest.mark.parametrize("status", ["sent", "partially_paid", "overdue", "draft"])
  async def test_returns_409_without_rendering_when_the_invoice_is_not_paid(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, status: str
  ) -> None:
    await seed(session, company, user, status=status)
    res = await client.get(URL, params={"variant": "paid"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_PAYMENT_CONFIRMATION_NOT_PAID"
    assert res.headers["cache-control"] == "private, no-store"
    assert render_spy.calls == []

  async def test_refuses_a_paid_credit_note(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    # invoices_credit_note_not_paid keeps a paid credit note out of the table, so the row is the credit note as it
    # can be stored; the route refuses it on credited_invoice_id before reading the status.
    original = await insert_invoice(session, company, user.id, status="credited", invoice_number="2620")
    await seed(session, company, user, credited_invoice_id=original, status="sent")
    res = await client.get(URL, params={"variant": "paid"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_PAYMENT_CONFIRMATION_NOT_PAID"

  async def test_renders_the_paid_invoice_and_names_the_file_as_a_betalningsbekraftelse(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, **PAID)
    statements: list[str] = []
    sync_session = session.sync_session

    from sqlalchemy import event

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
      statements.append(statement)

    engine = sync_session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
      res = await client.get(URL, params={"variant": "paid"})
    finally:
      event.remove(engine, "before_cursor_execute", record)
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert content_disposition_filename(res.headers["content-disposition"]) == "Betalningsbekraftelse-2621.pdf"
    assert res.headers["cache-control"] == "private, no-store"
    # The template gets the row as stored (status paid), so it is the one that stamps BETALD.
    assert render_spy.last.invoice["status"] == "paid"
    # Never a document-archive read: the paid copy is always a fresh render.
    assert not any("invoice_deliveries" in s or "document_attachments" in s for s in statements)

  async def test_keeps_the_invoice_filename_for_an_unknown_variant_value(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, **PAID)
    res = await client.get(URL, params={"variant": "evil"})
    assert res.status_code == 200
    assert content_disposition_filename(res.headers["content-disposition"]) == FILENAME


async def test_marks_pdf_generation_errors_as_private_and_non_cacheable(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  render_spy.fail = RuntimeError("render failed")
  res = await client.get(URL)
  assert res.status_code == 500
  assert res.headers["cache-control"] == "private, no-store"


async def test_credit_note_renders_with_the_original_number(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  """The route's credit-note branch: the original's number is read in the company and handed to the template."""
  original = await insert_invoice(session, company, user.id, status="credited", invoice_number="2620")
  await seed(session, company, user, credited_invoice_id=original)
  res = await client.get(URL)
  assert res.status_code == 200
  assert render_spy.last.original_invoice_number == "2620"
  assert "Kreditfaktura" in content_disposition_filename(res.headers["content-disposition"])
  assert (await session.execute(text("SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i"), {"i": INVOICE_ID})).scalar_one() == 0
