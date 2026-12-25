"""Port of src/app/api/supplier-invoices/[id]/self-billing-pdf/__tests__/route.test.ts (4). The renderer is mocked, as the
TS mocked it: this is about auth, the 404s and the file answer; one case renders for real."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.supplier_invoices.self_billing import document
from api.tests.banking.categorize_fakes import set_settings
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import SELF_BILLED, insert_si, put, rows
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PDF = b"%PDF-1.3 self-billing"
SNAPSHOT: dict[str, Any] = {
  "v": 1,
  "seller": {
    "name": "Exempel Energi AB", "org_number": None, "vat_number": "SE559988776601", "address_line1": "Bruksvägen 2", "address_line2": None,
    "postal_code": "662 30", "city": "Åmål", "country": "SE",
  },
  "buyer": {
    "name": "Exempelbolaget AB", "org_number": "5566778899", "vat_number": None, "address_line1": "Storgatan 1", "address_line2": None,
    "postal_code": "111 22", "city": "Stockholm", "country": "SE",
  },
  "pay_to": {"bankgiro": "5050-1055", "plusgiro": None, "iban": None, "bic": None, "clearing_number": None, "account_number": None},
  "agreement_ref": "Flexavtal 2026",
  "acceptance_text": "Godkänd enligt avtalet.",
  "credits": None,
}  # fmt: skip


@pytest.fixture
def rendered(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def render(**call: Any) -> bytes:
    calls.append(call)
    return PDF

  monkeypatch.setattr(document, "render_self_billing_pdf", render)
  return calls


async def self_billed(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  await set_settings(session, company, invoice_primary_color="#003366")
  invoice = await insert_si(
    session,
    company,
    user.id,
    **{
      **SELF_BILLED,
      "self_billing_snapshot": SNAPSHOT,
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "remaining_amount": 1250,
      **columns,
    },
  )
  line = {"description": "Flex", "quantity": 1, "unit": "st", "unit_price": 1000, "line_total": 1000, "vat_rate": 0.25, "vat_amount": 250}
  await put(session, "supplier_invoice_items", {"supplier_invoice_id": invoice, "sort_order": 0, "account_number": "4010", **line})
  return invoice


def url(invoice_id: Any, query: str = "") -> str:
  return f"/supplier-invoices/{invoice_id}/self-billing-pdf{query}"


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", url(uuid4()))).status_code == 401


async def test_returns_404_for_an_invoice_outside_the_company(client: httpx.AsyncClient, company: UUID, rendered: list[Any]) -> None:
  for invoice_id in (uuid4(), "si-1"):
    res = await client.get(url(invoice_id))
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SI_NOT_FOUND")
    assert res.headers["cache-control"] == "private, no-store"
  assert rendered == []


async def test_returns_404_for_an_ordinary_supplier_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rendered: list[Any]
) -> None:
  res = await client.get(url(await insert_si(session, company, user.id)))
  assert (res.status_code, res.json()["error"]["code"]) == (404, "SI_NOT_FOUND")
  assert rendered == []


async def test_renders_the_stored_row_and_its_frozen_parties_inline_on_request(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rendered: list[Any]
) -> None:
  invoice = await self_billed(session, company, user)
  res = await client.get(url(invoice, "?disposition=inline"))
  assert (res.status_code, res.content) == (200, PDF)
  assert (res.headers["content-type"], res.headers["cache-control"]) == ("application/pdf", "private, no-store")
  assert (res.headers["content-length"], res.headers["x-content-type-options"]) == (str(len(PDF)), "nosniff")
  assert res.headers["content-disposition"].startswith("inline;")
  [stored] = await rows(session, "SELECT supplier_invoice_number AS number FROM supplier_invoices")
  assert stored["number"] in res.headers["content-disposition"]
  [call] = rendered
  assert (call["invoice"]["supplier_invoice_number"], call["invoice"]["total"], call["invoice"]["is_credit_note"]) == (stored["number"], 1250, False)
  assert [item["description"] for item in call["items"]] == ["Flex"]
  assert (call["snapshot"], call["branding"]["primaryColor"]) == (SNAPSHOT, "#003366")

  assert (await client.get(url(invoice))).headers["content-disposition"].startswith("attachment;")


async def test_the_document_renders_from_the_stored_row(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  res = await client.get(url(await self_billed(session, company, user)))
  assert res.status_code == 200, res.text
  assert res.content.startswith(b"%PDF-")


async def test_a_failed_render_answers_its_own_code(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  async def broken(**_call: Any) -> bytes:
    raise RuntimeError("no fonts")

  monkeypatch.setattr(document, "render_self_billing_pdf", broken)
  res = await client.get(url(await self_billed(session, company, user)))
  assert res.json()["error"]["code"] == "SI_SELF_BILL_DOCUMENT_UNAVAILABLE"
  assert res.headers["cache-control"] == "private, no-store"
