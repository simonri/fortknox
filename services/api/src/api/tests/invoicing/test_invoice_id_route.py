"""Ports of src/app/api/invoices/[id]/__tests__/route.test.ts (10) and patch.test.ts (15): DELETE and PATCH
/invoices/{id}.

The TS queued each Supabase answer; here the drafts, customers and articles are inserted and the shared builder
(api.invoices.build_invoice_write) runs for real. A queued 0-row write (a concurrent send/finalize) is a competing
write landing between the read and the guarded write; a queued `{ error }` is a statement the database refuses. The
patch suite's mocked VAT rules are the real ones, except where a case narrowed the permitted rates (patched the same
way). Riksbanken is not reached: every body is SEK.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.events.bus import event_bus
from api.invoices import build_invoice_write, drafts, vat_rules
from api.invoices.vat_rules import VatRateOption
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, refuse, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE = UUID("6c7d8e9f-0a1b-4c2d-8e3f-4a5b6c7d8e01")
CUSTOMER = UUID("11111111-1111-4111-8111-111111111111")

VALID_BODY: dict[str, Any] = {
  "customer_id": str(CUSTOMER),
  "invoice_date": "2026-06-15",
  "due_date": "2026-07-15",
  "currency": "SEK",
  "items": [{"description": "Konsult", "quantity": 10, "unit": "tim", "unit_price": 1000, "vat_rate": 25}],
}


def spy_emits(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  emitted: list[Any] = []
  real = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    emitted.append(evt)
    return await real(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return emitted


async def customer(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  return await insert_customer(session, company, user.id, "Kund AB", **{"id": CUSTOMER, "customer_type": "swedish_business", **columns})


async def draft(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  await upsert_settings(session, company, user.id, vat_registered=True)
  return await insert_invoice(session, company, user.id, **{"id": INVOICE, "status": "draft", **columns})


async def items_of(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  return [
    dict(r) for r in (await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :id ORDER BY sort_order"), {"id": invoice_id})).mappings()
  ]


# ── route.test.ts: DELETE ────────────────────────────────────────────────────────────────────────────────────────


class TestDelete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    res = await anonymous(app, "DELETE", f"/invoices/{INVOICE}")
    assert res.status_code == 401

  async def test_returns_404_when_invoice_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.delete(f"/invoices/{INVOICE}")).status_code == 404

  async def test_rejects_cancellation_of_a_non_draft_invoice(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await draft(session, company, user, status="sent", invoice_number="F-2026099")
    res = await client.delete(f"/invoices/{INVOICE}")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_DELETE_NOT_DRAFT"

  async def test_cancels_a_numbered_draft_retaining_the_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await draft(session, company, user, invoice_number="F-2026001")
    res = await client.delete(f"/invoices/{INVOICE}")
    assert res.status_code == 200
    assert res.json()["data"] == {"cancelled": True, "invoice_number": "F-2026001"}
    row = await invoice_row(session, INVOICE)
    assert (row["status"], row["invoice_number"]) == ("cancelled", "F-2026001")

  async def test_hard_deletes_an_unnumbered_draft_and_emits_an_audit_event(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await draft(session, company, user, invoice_number=None)
    emitted = spy_emits(monkeypatch)
    res = await client.delete(f"/invoices/{INVOICE}")
    assert res.status_code == 200
    assert res.json()["data"] == {"deleted": True}
    assert (await session.execute(text("SELECT count(*) FROM invoices WHERE id = :id"), {"id": INVOICE})).scalar_one() == 0
    deleted = [e for e in emitted if e.type == "invoice.draft_deleted"]
    assert len(deleted) == 1
    payload = deleted[0].payload
    assert (payload.invoice_id, payload.company_id, payload.user_id) == (str(INVOICE), str(company), str(user.id))

  async def test_returns_409_cancel_race_when_an_unnumbered_draft_is_finalized_concurrently(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await draft(session, company, user, invoice_number=None)
    real_execute = AsyncSession.execute

    async def finalize_first(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "DELETE FROM invoices" in str(statement):
        await real_execute(self, text("UPDATE invoices SET invoice_number = 'F001' WHERE id = :id"), {"id": INVOICE})
      return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", finalize_first)
    res = await client.delete(f"/invoices/{INVOICE}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_CANCEL_RACE"

  async def test_returns_409_cancel_race_when_status_flipped_between_fetch_and_update(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await draft(session, company, user, invoice_number="F-2026001")
    real_execute = AsyncSession.execute

    async def send_first(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "SET status = 'cancelled'" in str(statement):
        await real_execute(self, text("UPDATE invoices SET status = 'sent' WHERE id = :id"), {"id": INVOICE})
      return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", send_first)
    res = await client.delete(f"/invoices/{INVOICE}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_CANCEL_RACE"

  async def test_returns_500_when_the_cancel_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await draft(session, company, user, invoice_number="F-2026001")
    async with refuse(session, "invoices", "UPDATE", "cancel update failed"):
      res = await client.delete(f"/invoices/{INVOICE}")
    assert res.status_code == 500


# ── route.test.ts + patch.test.ts: PATCH ─────────────────────────────────────────────────────────────────────────


async def patch(client: httpx.AsyncClient, body: Any = None) -> httpx.Response:
  return await client.patch(f"/invoices/{INVOICE}", json=VALID_BODY if body is None else body)


class TestPatch:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "PATCH", f"/invoices/{INVOICE}", json=VALID_BODY)).status_code == 401

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await patch(client, {"currency": "SEK"})).status_code == 400

  async def test_returns_404_when_the_invoice_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await patch(client)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"

  @pytest.mark.parametrize(
    "columns",
    [
      pytest.param({"status": "sent", "invoice_number": "F-1"}, id="a sent invoice"),
      pytest.param({"invoice_number": "F-1", "journal_entry_id": "je"}, id="a draft that already carries a journal entry"),
      pytest.param({"is_self_billed": True, "external_invoice_number": "K-1"}, id="a received self-billing invoice"),
      pytest.param({"invoice_number": "KR-F-2026001", "credited_invoice_id": "credit"}, id="a credit-note draft"),
    ],
  )
  async def test_returns_409_update_not_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, columns: dict[str, Any]
  ) -> None:
    if columns.get("journal_entry_id") == "je":
      from api.tests.invoicing.conftest import insert_draft_entry

      # Postgres refuses such a row; the route's own guard is what this asks (rolled back with the test).
      await session.execute(text("ALTER TABLE invoices DROP CONSTRAINT invoices_draft_has_no_verifikat"))
      columns = {**columns, "journal_entry_id": await insert_draft_entry(session, company, user.id)}
    if columns.get("credited_invoice_id") == "credit":
      original = await insert_invoice(session, company, user.id, status="sent", invoice_number="F-2026001")
      columns = {**columns, "credited_invoice_id": original}
    await customer(session, company, user)
    await draft(session, company, user, **columns)
    res = await patch(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_UPDATE_NOT_DRAFT"

  async def test_returns_404_customer_not_found(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await draft(session, company, user)
    res = await patch(client)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_NOT_FOUND"

  async def test_updates_a_draft_and_returns_it_without_emitting_invoice_created(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await customer(session, company, user)
    await draft(session, company, user, invoice_number="F-1", customer_id=CUSTOMER)
    emitted = spy_emits(monkeypatch)
    res = await patch(client)
    assert res.status_code == 200
    body = res.json()
    assert body["data"]["id"] == str(INVOICE)
    assert body["data"]["status"] == "draft"
    assert body["data"]["invoice_number"] == "F-1"
    assert "warnings" not in body
    assert [e for e in emitted if e.type == "invoice.created"] == []
    row = await invoice_row(session, INVOICE)
    assert (float(row["subtotal"]), float(row["vat_amount"]), float(row["total"])) == (10000, 2500, 12500)
    assert [(i["description"], float(i["line_total"]), float(i["vat_amount"])) for i in await items_of(session, INVOICE)] == [("Konsult", 10000, 2500)]

  async def test_returns_the_vat_treatment_warning_for_an_eu_business_without_a_validated_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await customer(session, company, user, customer_type="eu_business", vat_number="DE123456789", vat_number_validated=False, country="DE")
    await draft(session, company, user)
    res = await patch(client)
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(INVOICE)
    assert [w["code"] for w in res.json()["warnings"]] == ["EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED"]

  async def test_returns_409_drops_order_link_when_the_new_lines_drop_a_kundorder_link(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await customer(session, company, user)
    await draft(session, company, user)
    order_id = (
      await session.execute(
        text("INSERT INTO sales_orders (company_id, user_id, customer_id) VALUES (:c, :u, :cu) RETURNING id"), {"c": company, "u": user.id, "cu": CUSTOMER}
      )
    ).scalar_one()
    order_item = (
      await session.execute(
        text("""
          INSERT INTO sales_order_items (company_id, sales_order_id, sort_order, line_type, description, quantity, unit, unit_price, vat_rate, line_total)
          VALUES (:c, :o, 0, 'product', 'Konsult', 10, 'tim', 1000, 25, 10000) RETURNING id
        """),
        {"c": company, "o": order_id},
      )
    ).scalar_one()
    await session.execute(
      text(
        "INSERT INTO invoice_items (invoice_id, description, quantity, unit_price, line_total, sales_order_item_id) VALUES (:i, 'Konsult', 10, 1000, 10000, :s)"
      ),
      {"i": INVOICE, "s": order_item},
    )
    res = await patch(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_UPDATE_DROPS_ORDER_LINK"
    # The linked line is still there.
    assert [i["sales_order_item_id"] for i in await items_of(session, INVOICE)] == [order_item]

  async def test_keeps_a_vat_treatment_the_draft_stated_over_the_api(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await customer(session, company, user)
    await draft(session, company, user, vat_treatment_override="export", delivery_country="NO")
    body = {**VALID_BODY, "items": [{"description": "Pallställ", "quantity": 2, "unit": "st", "unit_price": 5000, "vat_rate": 0}]}
    res = await patch(client, body)
    assert res.status_code == 200
    row = await invoice_row(session, INVOICE)
    assert (row["vat_treatment"], row["moms_ruta"], row["vat_treatment_override"], row["delivery_country"]) == ("export", "36", "export", "NO")

  async def test_refuses_the_edit_when_the_kept_statement_no_longer_holds(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await customer(session, company, user)
    await draft(session, company, user, vat_treatment_override="reverse_charge", delivery_country="DE")
    before = await invoice_row(session, INVOICE)
    body = {**VALID_BODY, "items": [{"description": "Pallställ", "quantity": 2, "unit": "st", "unit_price": 5000, "vat_rate": 0}]}
    res = await patch(client, body)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_VAT_TREATMENT_BUYER_VAT_NUMBER_REQUIRED"
    assert (await invoice_row(session, INVOICE))["updated_at"] == before["updated_at"]

  async def test_returns_409_when_the_draft_is_sent_concurrently(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await customer(session, company, user)
    await draft(session, company, user)
    real = build_invoice_write.build_invoice_write_data

    async def then_send(session_: AsyncSession, **kwargs: Any) -> Any:
      result = await real(session_, **kwargs)
      await session_.execute(text("UPDATE invoices SET status = 'sent', invoice_number = 'F9' WHERE id = :id"), {"id": INVOICE})
      return result

    monkeypatch.setattr(build_invoice_write, "build_invoice_write_data", then_send)
    res = await patch(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_UPDATE_NOT_DRAFT"

  async def test_passes_through_a_vat_rule_violation_from_the_shared_builder(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(vat_rules, "get_permitted_vat_rates", lambda *_a, **_k: [VatRateOption(0, "0%", "reverse_charge")])
    await customer(session, company, user, customer_type="eu_business", vat_number_validated=True, country="DE")
    await draft(session, company, user)
    res = await patch(client)
    assert res.json()["error"]["code"] == "INVOICE_CREATE_VAT_RULE_VIOLATION"

  async def test_refuses_an_article_id_of_another_company_before_writing_anything(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    from api.tests.tenancy.conftest import make_company

    other = await make_company(session, user, name="Other AB", active=False)
    foreign_article = uuid4()
    await session.execute(
      text("INSERT INTO articles (id, company_id, user_id, article_number, name) VALUES (:id, :c, :u, 'A1', 'Främmande')"),
      {"id": foreign_article, "c": other, "u": user.id},
    )
    await customer(session, company, user)
    await draft(session, company, user)
    before = await invoice_row(session, INVOICE)
    body = {
      **VALID_BODY,
      "invoice_date": "2026-07-14",
      "due_date": "2026-08-13",
      "items": [{"description": "Konsult", "quantity": 1, "unit": "tim", "unit_price": 1000, "vat_rate": 25, "article_id": str(foreign_article)}],
    }
    res = await patch(client, body)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CREATE_ARTICLE_INVALID"
    assert res.json()["error"]["details"]["invalidArticleIds"] == [str(foreign_article)]
    assert (await invoice_row(session, INVOICE))["updated_at"] == before["updated_at"]
    assert await items_of(session, INVOICE) == []

  async def test_refuses_to_turn_a_numbered_faktura_draft_into_a_proforma(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await customer(session, company, user)
    await draft(session, company, user, invoice_number="F-042", document_type="invoice")
    res = await patch(client, {**VALID_BODY, "document_type": "proforma"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_UPDATE_DOCUMENT_TYPE_LOCKED"
    assert res.json()["error"]["details"] == {"from": "invoice", "to": "proforma"}
    assert (await invoice_row(session, INVOICE))["document_type"] == "invoice"


DELIVERY_FIELDS = {
  "name": "Exempelbutiken Centrum",
  "address_line1": "Provgatan 12",
  "address_line2": "Lastkaj 3",
  "postal_code": "111 22",
  "city": "Exempelstad",
  "country": "",
}


class TestPatchDeliveryAddress:
  """The delivery address from the editor (crm#1547)."""

  async def seed(self, session: AsyncSession, company: UUID, user: User) -> None:
    await customer(session, company, user)
    await draft(session, company, user, invoice_number=None, delivery_address=json.dumps({**DELIVERY_FIELDS, "name": "Gamla lagret", "country": None}))

  async def test_saves_it_with_an_unstated_country_as_null(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await self.seed(session, company, user)
    assert (await patch(client, {**VALID_BODY, "delivery_address": DELIVERY_FIELDS})).status_code == 200
    assert (await invoice_row(session, INVOICE))["delivery_address"] == {**DELIVERY_FIELDS, "country": None}

  async def test_clears_it_when_every_field_is_empty(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await self.seed(session, company, user)
    empty = dict.fromkeys(DELIVERY_FIELDS, "")
    assert (await patch(client, {**VALID_BODY, "delivery_address": empty})).status_code == 200
    # SQL NULL, not a jsonb null.
    assert await session.scalar(text("SELECT delivery_address IS NULL FROM invoices WHERE id = :id"), {"id": INVOICE}) is True

  async def test_leaves_it_alone_when_the_body_does_not_carry_it(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await self.seed(session, company, user)
    assert (await patch(client)).status_code == 200
    assert (await invoice_row(session, INVOICE))["delivery_address"]["name"] == "Gamla lagret"

  async def test_refuses_a_country_that_is_not_a_code(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await self.seed(session, company, user)
    assert (await patch(client, {**VALID_BODY, "delivery_address": {**DELIVERY_FIELDS, "country": "Norge"}})).status_code == 400
    assert (await invoice_row(session, INVOICE))["delivery_address"]["name"] == "Gamla lagret"


async def test_is_editable_draft_matches_the_detail_pages_gate() -> None:
  """Not in the TS route suites: the shared predicate the PATCH guard reads (an open quote stays editable)."""
  assert drafts.is_editable_invoice_draft({"status": "draft", "quote_status": "open"})
  assert not drafts.is_editable_invoice_draft({"status": "draft", "quote_status": "accepted"})
  assert json.dumps(drafts.is_editable_invoice_draft({"status": "sent"})) == "false"
