"""Port of src/extensions/general/invoice-inbox/__tests__/purchase-category-route.test.ts (14 cases, new at f55bc8614): PUT
/items/:id/purchase-category, a person says what an underlag bought, and what GET /items/:id answers about it. The rules
are api.documents.inbox_purchase_category's (test_inbox_purchase_category.py); this pins the door: the id, the body, the
failures and the answer. Three Python-only cases hold the evidence read against real templates and suppliers."""

import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_inbox_item, replica
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.purchasing.conftest import fetch_row, set_role
from api.tests.purchasing.inbox_harness import body_of, invoice_inbox_registered, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["invoice_inbox_registered"]

READING: dict[str, Any] = {"supplier": {"name": None}, "invoice": {"currency": "SEK"}, "lineItems": [], "totals": {"total": 1}}
HARDWARE = "expense.equipment.hardware"


async def item(session: AsyncSession, company: UUID, user: User, reading: dict[str, Any] = READING, **columns: Any) -> str:
  return str(await insert_inbox_item(session, company, user.id, extracted_data=json.dumps(reading), **columns))


async def supplier(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  values = {"id": uuid4(), "company_id": company, "user_id": user.id, "name": "Clas Ohlson", **columns}
  await session.execute(text(f"INSERT INTO suppliers ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def put(session: AsyncSession, company: UUID, user: User, item_id: str | None, body: Any) -> Any:
  ctx, _, _ = make_ctx(session, company, user.id)
  query = {"_id": item_id} if item_id else None
  return await route("PUT", "/items/:id/purchase-category")(make_request("PUT", f"/items/{item_id}/purchase-category", body, query=query), ctx)


async def detail(session: AsyncSession, company: UUID, user: User, item_id: str) -> dict[str, Any]:
  ctx, _, _ = make_ctx(session, company, user.id)
  response = await route("GET", "/items/:id")(make_request("GET", f"/items/{item_id}", query={"_id": item_id}), ctx)
  assert response.status_code == 200
  return body_of(response)["data"]


class TestPutPurchaseCategory:
  @pytest.mark.usefixtures("invoice_inbox_registered")
  async def test_refuses_viewers(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    item_id = await item(session, company, user)
    await set_role(session, company, user.id, "viewer")
    response = await client.put(f"/extensions/ext/invoice-inbox/items/{item_id}/purchase-category", json={"code": HARDWARE})
    assert response.status_code == 403
    row = await fetch_row(session, "invoice_inbox_items", item_id)
    assert row is not None and row["extracted_data"] == READING

  async def test_400_without_an_id(self, session: AsyncSession, company: UUID, user: User) -> None:
    response = await put(session, company, user, None, {"code": HARDWARE})
    assert (response.status_code, body_of(response)["error"]["code"]) == (400, "VALIDATION_ERROR")

  async def test_400_for_a_code_outside_the_taxonomy_or_no_body_writing_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    item_id = await item(session, company, user)
    response = await put(session, company, user, item_id, {"code": "computers"})
    error = body_of(response)["error"]
    assert (response.status_code, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["message"] == "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
    assert (await put(session, company, user, item_id, {})).status_code == 400
    assert (await put(session, company, user, item_id, None)).status_code == 400
    row = await fetch_row(session, "invoice_inbox_items", item_id)
    assert row is not None and row["extracted_data"] == READING

  async def test_404_when_the_item_is_not_the_companys(self, session: AsyncSession, company: UUID, user: User) -> None:
    other_user = await insert_user(session)
    other = await insert_company(session, other_user)
    foreign = str(await insert_inbox_item(session, other, other_user, extracted_data=json.dumps(READING)))
    response = await put(session, company, user, foreign, {"code": HARDWARE})
    assert (response.status_code, body_of(response)["error"]["code"]) == (404, "INBOX_ITEM_NOT_FOUND")

  async def test_409_once_the_item_is_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    async with replica(session):
      item_id = await item(session, company, user, created_supplier_invoice_id=uuid4())
    assert (await put(session, company, user, item_id, {"code": HARDWARE})).status_code == 409

  async def test_stores_the_choice_as_the_dashboards_and_answers_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    item_id = await item(session, company, user)
    response = await put(session, company, user, item_id, {"code": HARDWARE})
    assert response.status_code == 200
    assert body_of(response)["data"]["purchase_category"] == {"code": HARDWARE, "source": "person", "level": "Ditt val", "version": "pc-2026-10"}
    row = await fetch_row(session, "invoice_inbox_items", item_id)
    assert row is not None
    stored = row["extracted_data"]["purchaseCategory"]
    assert (stored["code"], stored["source"], stored["set_via"]) == (HARDWARE, "person", "dashboard")

  async def test_400_for_an_every_time_that_is_not_a_boolean(self, session: AsyncSession, company: UUID, user: User) -> None:
    item_id = await item(session, company, user)
    assert (await put(session, company, user, item_id, {"code": HARDWARE, "every_time": "ja"})).status_code == 400

  async def test_409_inbox_item_no_supplier_for_every_time_on_an_item_without_a_matched_supplier(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    response = await put(session, company, user, await item(session, company, user), {"code": HARDWARE, "every_time": True})
    assert (response.status_code, body_of(response)["error"]["code"]) == (409, "INBOX_ITEM_NO_SUPPLIER")

  async def test_every_time_makes_the_choice_the_matched_suppliers_instruction(self, session: AsyncSession, company: UUID, user: User) -> None:
    supplier_id = await supplier(session, company, user)
    item_id = await item(session, company, user, matched_supplier_id=supplier_id)
    assert (await put(session, company, user, item_id, {"code": HARDWARE, "every_time": True})).status_code == 200
    row = await fetch_row(session, "suppliers", supplier_id)
    assert row is not None and row["default_purchase_category"] == HARDWARE


class TestGetItem:
  async def test_carries_purchase_category_beside_the_item(self, session: AsyncSession, company: UUID, user: User) -> None:
    reading = {**READING, "purchaseCategory": {"code": "expense.travel.hotel", "source": "person", "set_at": "t"}}
    data = await detail(session, company, user, await item(session, company, user, reading))
    assert (data["purchase_category"]["code"], data["purchase_category"]["level"]) == ("expense.travel.hotel", "Ditt val")
    # Nothing in this reading points anywhere else.
    assert data["purchase_category_alternatives"] == []

  async def test_carries_the_alternatives_the_evidence_points_to_when_the_proposal_is_ambiguous(self, session: AsyncSession, company: UUID, user: User) -> None:
    reading = {**READING, "documentKind": "receipt", "merchantCategory": "restaurant"}
    data = await detail(session, company, user, await item(session, company, user, reading))
    assert data["purchase_category"] is None
    assert data["purchase_category_alternatives"] == [
      {"code": "expense.representation.client", "source": "merchant_category"},
      {"code": "expense.representation.staff", "source": "merchant_category"},
      {"code": "expense.travel.meals", "source": "merchant_category"},
    ]

  async def test_reads_the_counterpartys_history_by_its_normalized_name_and_by_alias(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(
      text("""
        INSERT INTO categorization_templates
          (company_id, user_id, counterparty_name, counterparty_aliases, debit_account, credit_account, occurrence_count, corrections, source, is_active)
        VALUES (:c, :u, 'telia', '{}', '6212', '1930', 12, 0, 'auto_learned', true),
               (:c, :u, 'mobilen', '{"acme telekom ab"}', '6212', '1930', 4, 2, 'auto_learned', true)
      """),
      {"c": company, "u": user.id},
    )
    names = {"Telia AB": "Stark", "Acme Telekom AB": "Trolig"}
    for name, level in names.items():
      data = await detail(session, company, user, await item(session, company, user, {**READING, "supplier": {"name": name}}))
      assert data["purchase_category"] == {"code": "expense.telecom.mobile", "source": "counterparty", "level": level, "version": "pc-2026-10"}

  async def test_the_matched_suppliers_instruction_is_ditt_val_unless_the_person_wrote_with_the_item(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier_id = await supplier(session, company, user, default_purchase_category="expense.telecom.internet")
    plain = await detail(session, company, user, await item(session, company, user, matched_supplier_id=supplier_id))
    assert (plain["purchase_category"]["code"], plain["purchase_category"]["source"]) == ("expense.telecom.internet", "instruction")
    context = json.dumps({"channel": "whatsapp", "caption": "Till kontoret"})
    captioned = await item(session, company, user, matched_supplier_id=supplier_id, channel_context=context)
    assert (await detail(session, company, user, captioned))["purchase_category"] is None

  async def test_falls_back_to_the_reading_when_the_history_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    reading = {**READING, "documentKind": "receipt", "merchantCategory": "taxi", "supplier": {"name": "Taxi Kurir"}}
    item_id = await item(session, company, user, reading)
    await session.execute(text("ALTER TABLE categorization_templates RENAME COLUMN corrections TO corrections_gone"))
    try:
      data = await detail(session, company, user, item_id)
    finally:
      await session.execute(text("ALTER TABLE categorization_templates RENAME COLUMN corrections_gone TO corrections"))
    assert (data["purchase_category"]["code"], data["purchase_category"]["source"]) == ("expense.travel.taxi", "merchant_category")


class TestAccountByWords:
  LINES = [{"description": "Fordonsskatt ABC123", "lineTotal": 1200}]

  async def test_carries_the_accounts_the_invoice_words_move_for_the_supplier_invoice_editor(self, session: AsyncSession, company: UUID, user: User) -> None:
    data = await detail(session, company, user, await item(session, company, user, {**READING, "lineItems": self.LINES}))
    assert data["account_by_words"]["5616"] == "5612"
    assert "5612" not in data["account_by_words"]

  async def test_is_empty_when_the_lines_name_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await detail(session, company, user, await item(session, company, user)))["account_by_words"] == {}

  async def test_is_empty_when_a_person_chose_another_category_for_the_item_than_the_lines_name(self, session: AsyncSession, company: UUID, user: User) -> None:
    choice = {"code": "expense.vehicle.congestion_tax", "source": "person", "set_at": "t"}
    data = await detail(session, company, user, await item(session, company, user, {**READING, "lineItems": self.LINES, "purchaseCategory": choice}))
    assert data["account_by_words"] == {}
