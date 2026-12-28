"""Port of src/app/api/invoices/[id]/cancel/__tests__/route.test.ts over real Postgres: POST /invoices/{id}/cancel and
api.invoices.cancel_quote_or_proforma."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices.cancel_quote_or_proforma import cancel_quote_or_proforma
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, invoice_row, refuse, set_role
from api.tests.invoicing.test_invoice_id_route import spy_emits
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def cancelled(emitted: list[Any]) -> list[Any]:
  return [e.payload for e in emitted if e.type == "invoice.cancelled"]


class TestCancelRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    quote = await insert_invoice(session, company, user.id, status="sent", invoice_number="O1", document_type="quote")
    assert (await anonymous(app, "POST", f"/invoices/{quote}/cancel")).status_code == 401
    assert (await invoice_row(session, quote))["status"] == "sent"

  async def test_returns_404_when_the_document_does_not_exist_in_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_invoice(session, other, user.id, status="sent", invoice_number="O1", document_type="quote")
    for invoice in (foreign, uuid4()):
      res = await client.post(f"/invoices/{invoice}/cancel")
      assert res.status_code == 404
      assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    assert (await invoice_row(session, foreign))["status"] == "sent"

  @pytest.mark.parametrize("document_type", ["invoice", "credit_note"])
  async def test_returns_400_for_a_sales_document_and_writes_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, document_type: str
  ) -> None:
    # document_type 'credit_note' is no stored value (the CHECK refuses it): a credit note is a row with
    # credited_invoice_id, whose type reads 'invoice'.
    credited = await insert_invoice(session, company, user.id, status="credited", invoice_number="F1") if document_type == "credit_note" else None
    invoice = await insert_invoice(session, company, user.id, status="draft", credited_invoice_id=credited)
    emitted = spy_emits(monkeypatch)

    res = await client.post(f"/invoices/{invoice}/cancel")

    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CANCEL_NOT_QUOTE_OR_PROFORMA"
    assert res.json()["error"]["details"] == {"documentType": "invoice"}
    assert (await invoice_row(session, invoice))["status"] == "draft"
    assert cancelled(emitted) == []

  @pytest.mark.parametrize("document_type", ["quote", "proforma"])
  async def test_cancels_a_quote_or_proforma_and_records_who_did_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, document_type: str
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="O1", document_type=document_type)
    emitted = spy_emits(monkeypatch)

    res = await client.post(f"/invoices/{invoice}/cancel")

    assert res.status_code == 200
    assert res.json()["data"]["status"] == "cancelled"
    assert (await invoice_row(session, invoice))["status"] == "cancelled"
    [payload] = cancelled(emitted)
    assert (payload.user_id, payload.company_id) == (str(user.id), str(company))
    assert (payload.invoice["id"], payload.invoice["status"]) == (str(invoice), "cancelled")

  async def test_answers_an_already_cancelled_document_unchanged_with_no_second_event(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="cancelled", document_type="quote")
    before = await invoice_row(session, invoice)
    emitted = spy_emits(monkeypatch)

    res = await client.post(f"/invoices/{invoice}/cancel")

    assert res.status_code == 200
    assert res.json()["data"]["status"] == "cancelled"
    assert (await invoice_row(session, invoice))["updated_at"] == before["updated_at"]
    assert cancelled(emitted) == []

  async def test_returns_409_when_the_status_changed_between_the_read_and_the_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="draft", invoice_number="O1", document_type="quote")
    emitted = spy_emits(monkeypatch)
    real_execute = AsyncSession.execute

    async def send_first(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "SET status = 'cancelled'" in str(statement):
        await real_execute(self, text("UPDATE invoices SET status = 'sent' WHERE id = :id"), {"id": invoice})
      return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", send_first)
    res = await client.post(f"/invoices/{invoice}/cancel")

    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_CANCEL_RACE"
    assert cancelled(emitted) == []

  async def test_a_viewer_may_not_cancel(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="O1", document_type="quote")
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(f"/invoices/{invoice}/cancel")).status_code == 403
    assert (await invoice_row(session, invoice))["status"] == "sent"

  async def test_a_failed_update_answers_500(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="O1", document_type="quote")
    async with refuse(session, "invoices", "UPDATE", "row is locked"):
      res = await client.post(f"/invoices/{invoice}/cancel")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"

  async def test_a_dry_run_checks_and_stops_before_the_write(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="O1", document_type="quote")
    result = await cancel_quote_or_proforma(session, company_id=company, user_id=user.id, invoice_id=str(invoice), dry_run=True)
    assert (result.ok, result.dry_run, result.already_cancelled) == (True, True, False)
    assert (await invoice_row(session, invoice))["status"] == "sent"
