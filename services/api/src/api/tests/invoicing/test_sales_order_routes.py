"""Ports of src/app/api/sales-orders/__tests__ (60): route.test.ts (13), id-route.test.ts (20), create-invoice.test.ts
(10), deliver.test.ts (9), transition.test.ts (8).

The TS queued each Supabase answer over the makeSalesOrder fixtures; here the order, its lines, the customer and any
linked invoice lines are inserted and the services run against them. A queued "invoiced quantity" is a live invoice
line linked to the order line. A queued 0-row write or a trigger refusal (a race) is a competing write landing between
the service's read and its guarded write. create-invoice's mocked builder is the real one.
"""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.events.bus import event_bus
from api.invoices import build_invoice_write
from api.models.user import User
from api.sales_orders import endpoints as order_endpoints
from api.sales_orders import load, register_delivery
from api.tests.invoicing.conftest import encrypt_personnummer, insert_customer, insert_invoice, set_role, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORDER = UUID("a1000000-0000-4000-8000-000000000001")
ORDER_2 = UUID("a1000000-0000-4000-8000-000000000002")
CUSTOMER = UUID("c1000000-0000-4000-8000-000000000001")
ITEM_1 = UUID("d1000000-0000-4000-8000-000000000001")
ITEM_2 = UUID("d1000000-0000-4000-8000-000000000002")

VALID_LINE = {"description": "Konsulttimme", "quantity": 10, "unit": "h", "unit_price": 100, "vat_rate": 25}
URL = f"/sales-orders/{ORDER}"


async def order_customer(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  """makeOrderCustomer: Testbrand AB, a Swedish business on 30 days."""
  values = {"id": CUSTOMER, "customer_type": "swedish_business", "email": "test@testbrand.example", "default_payment_terms": 30, **columns}
  return await insert_customer(session, company, user.id, "Testbrand AB", **values)


async def insert_order(session: AsyncSession, company: UUID, user: User, *, order_id: UUID = ORDER, **columns: Any) -> UUID:
  """makeSalesOrder: OR-1, draft, SEK 1 000 + 250, dated 2026-09-01, for Testbrand AB."""
  if not await session.scalar(text("SELECT 1 FROM customers WHERE id = :id"), {"id": CUSTOMER}):
    await order_customer(session, company, user)
  values: dict[str, Any] = {
    "id": order_id,
    "company_id": company,
    "user_id": user.id,
    "customer_id": CUSTOMER,
    "order_number": "OR-1" if order_id == ORDER else f"OR-{str(order_id)[-1]}",
    "status": "draft",
    "order_date": "2026-09-01",
    "currency": "SEK",
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    **columns,
  }
  casts = {"order_date": "CAST(CAST(:order_date AS text) AS date)", "confirmed_at": "CAST(CAST(:confirmed_at AS text) AS timestamptz)"}
  await session.execute(text(f"INSERT INTO sales_orders ({', '.join(values)}) VALUES ({', '.join(casts.get(k, f':{k}') for k in values)})"), values)
  return order_id


async def insert_item(session: AsyncSession, company: UUID, *, order_id: UUID = ORDER, **columns: Any) -> UUID:
  """makeSalesOrderItem: 10 h Konsulttimme at 100, 25 %."""
  values: dict[str, Any] = {
    "id": ITEM_1,
    "company_id": company,
    "sales_order_id": order_id,
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimme",
    "quantity": 10,
    "delivered_qty": 0,
    "unit": "h",
    "unit_price": 100,
    "vat_rate": 25,
    "line_total": 1000,
    **columns,
  }
  await session.execute(text(f"INSERT INTO sales_order_items ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def invoice_lines(session: AsyncSession, company: UUID, user: User, item_id: UUID, quantity: float, *, status: str = "sent", **invoice: Any) -> UUID:
  """invoicedRow(item, qty): a live invoice carrying `quantity` of the order line."""
  invoice_id = await insert_invoice(session, company, user.id, status=status, invoice_number=f"F-{uuid4().hex[:6]}", customer_id=CUSTOMER, **invoice)
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, description, quantity, unit_price, line_total, sales_order_item_id)
      VALUES (:i, 'Konsulttimme', CAST(:q AS numeric), 100, CAST(:q AS numeric) * 100, :s)
    """),
    {"i": invoice_id, "q": quantity, "s": item_id},
  )
  return invoice_id


async def confirmed(session: AsyncSession, company: UUID, user: User, delivered: float = 0, **item: Any) -> None:
  await insert_order(session, company, user, status="confirmed", confirmed_at="2026-09-01T10:00:00Z")
  await insert_item(session, company, delivered_qty=delivered, **item)


async def order_row(session: AsyncSession, order_id: UUID = ORDER) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM sales_orders WHERE id = :id"), {"id": order_id})).mappings().first()
  return dict(row) if row else None


def wrap(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, after: Callable[[], Awaitable[None]]) -> None:
  """Run `after` once the wrapped call has returned: the competing write lands between the read and the guarded write."""
  real = getattr(module, name)

  async def wrapped(*args: Any, **kwargs: Any) -> Any:
    result = await real(*args, **kwargs)
    await after()
    return result

  monkeypatch.setattr(module, name, wrapped)


# ── route.test.ts: GET /sales-orders ─────────────────────────────────────────────────────────────────────────────


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/sales-orders")).status_code == 401

  async def test_returns_400_for_an_unknown_status_filter(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/sales-orders", params={"status": "shipped"})).status_code == 400

  async def test_lists_orders_decorated_with_invoiced_quantities_and_progress(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company, quantity=10, delivered_qty=10)
    await insert_order(session, company, user, order_id=ORDER_2, status="confirmed", order_date="2026-08-01")
    await insert_order(session, company, user, order_id=uuid4(), order_number="OR-9", status="draft")
    await invoice_lines(session, company, user, ITEM_1, 4)

    res = await client.get("/sales-orders", params={"status": "draft", "q": "OR-1"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert [o["id"] for o in data] == [str(ORDER)]
    assert (data[0]["items"][0]["invoiced_qty"], data[0]["items"][0]["remaining_qty"]) == (4, 6)
    assert data[0]["delivery_progress"] == "full"
    assert data[0]["invoicing_progress"] == "partial"

    everything = (await client.get("/sales-orders")).json()["data"]
    assert {o["id"]: o["delivery_progress"] for o in everything}[str(ORDER_2)] == "none"

  async def test_returns_an_empty_list_when_there_are_no_orders(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/sales-orders")
    assert res.status_code == 200
    assert res.json()["data"] == []


# ── route.test.ts: POST /sales-orders ────────────────────────────────────────────────────────────────────────────


class TestCreate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    res = await anonymous(app, "POST", "/sales-orders", json={"customer_id": str(CUSTOMER), "items": [VALID_LINE]})
    assert res.status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "viewer")
    res = await client.post("/sales-orders", json={"customer_id": str(CUSTOMER), "items": [VALID_LINE]})
    assert res.status_code == 403

  async def test_returns_400_when_items_are_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/sales-orders", json={"customer_id": str(CUSTOMER)})).status_code == 400

  async def test_returns_400_when_customer_id_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/sales-orders", json={"customer_id": "kund-1", "items": [VALID_LINE]})).status_code == 400

  async def test_returns_400_for_a_product_line_with_an_empty_description(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/sales-orders", json={"customer_id": str(CUSTOMER), "items": [{**VALID_LINE, "description": "   "}]})
    assert res.status_code == 400

  async def test_returns_400_for_a_marking_longer_than_the_invoice_holds(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await order_customer(session, company, user)
    res = await client.post("/sales-orders", json={"customer_id": str(CUSTOMER), "invoice_marking": "P" * 201, "items": [VALID_LINE]})
    assert res.status_code == 400
    assert await session.scalar(text("SELECT count(*) FROM sales_orders WHERE company_id = :c"), {"c": company}) == 0

  async def test_returns_404_when_the_customer_does_not_exist_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/sales-orders", json={"customer_id": str(CUSTOMER), "items": [VALID_LINE]})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CUSTOMER_NOT_FOUND"

  async def test_returns_400_invoice_create_vat_rule_violation_for_a_rate_the_customer_type_forbids(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await order_customer(session, company, user, customer_type="non_eu_business")
    res = await client.post("/sales-orders", json={"customer_id": str(CUSTOMER), "items": [{**VALID_LINE, "vat_rate": 20}]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CREATE_VAT_RULE_VIOLATION"
    assert await session.scalar(text("SELECT count(*) FROM sales_orders WHERE company_id = :c"), {"c": company}) == 0

  async def test_creates_a_draft_order_and_answers_201_with_the_loaded_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await order_customer(session, company, user)
    await upsert_settings(session, company, user.id, next_sales_order_number=1)
    res = await client.post(
      "/sales-orders",
      json={
        "customer_id": str(CUSTOMER),
        "order_date": "2026-09-01",
        "invoice_marking": "PO-4711",
        "items": [VALID_LINE, {"line_type": "text", "description": "Leverans v.36", "quantity": 0, "unit": "", "unit_price": 0}],
      },
    )
    assert res.status_code == 201
    data = res.json()["data"]
    assert data["order_number"] == "OR-1"
    assert data["status"] == "draft"
    assert (data["delivery_progress"], data["invoicing_progress"]) == ("none", "none")
    row = await order_row(session, UUID(data["id"]))
    assert row is not None
    assert (row["company_id"], row["user_id"], row["customer_id"]) == (company, user.id, CUSTOMER)
    assert row["invoice_marking"] == "PO-4711"
    assert (float(row["subtotal"]), float(row["vat_amount"]), float(row["total"])) == (1000, 250, 1250)
    assert len(data["items"]) == 2


# ── id-route.test.ts: GET /sales-orders/{id} ─────────────────────────────────────────────────────────────────────


class TestGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_returns_404_when_the_order_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(URL)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_FOUND"

  async def test_returns_the_order_with_sorted_lines_derived_quantities_and_a_masked_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await order_customer(session, company, user, customer_type="individual", personal_number=encrypt_personnummer("199001011234"))
    await insert_order(session, company, user)
    await insert_item(session, company, id=ITEM_2, sort_order=1, quantity=5)
    await insert_item(session, company, id=ITEM_1, sort_order=0, quantity=10, delivered_qty=3)
    await invoice_lines(session, company, user, ITEM_1, 2)

    res = await client.get(URL)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["id"] == str(ORDER)
    assert [i["id"] for i in data["items"]] == [str(ITEM_1), str(ITEM_2)]
    assert (data["items"][0]["invoiced_qty"], data["items"][0]["remaining_qty"]) == (2, 8)
    assert (data["items"][1]["invoiced_qty"], data["items"][1]["remaining_qty"]) == (0, 5)
    assert (data["delivery_progress"], data["invoicing_progress"]) == ("partial", "partial")
    # The embedded customer never carries the raw personnummer out.
    assert "199001011234" not in res.text
    # No source document to read.
    assert data["source_document"] is None

  async def test_carries_the_offert_or_proforma_the_order_was_created_from_read_in_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    from api.tests.tenancy.conftest import make_company

    await order_customer(session, company, user)
    quote = await insert_invoice(session, company, user.id, document_type="quote", invoice_number="O-1042", customer_id=CUSTOMER)
    await insert_order(session, company, user, source_invoice_id=quote)
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.json()["data"]["source_document"] == {"document_type": "quote", "invoice_number": "O-1042"}

    other = await make_company(session, user, name="Other AB", active=False)
    assert await load.load_sales_order_source_document(session, other, quote) == (None, None)

  async def test_still_answers_the_order_when_the_source_document_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await order_customer(session, company, user)
    quote = await insert_invoice(session, company, user.id, document_type="quote", invoice_number="O-1042", customer_id=CUSTOMER)
    await insert_order(session, company, user, source_invoice_id=quote)
    real_execute = AsyncSession.execute

    async def refuse_source(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "SELECT document_type, invoice_number FROM invoices" in str(statement):
        return await real_execute(self, text("SELECT 1/0"))
      return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", refuse_source)
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(ORDER)
    assert res.json()["data"]["source_document"] is None


# ── id-route.test.ts: PATCH /sales-orders/{id} ───────────────────────────────────────────────────────────────────


class TestPatch:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "PATCH", URL, json={"notes": "x"})).status_code == 401

  async def test_returns_400_for_an_empty_items_array(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(URL, json={"items": []})).status_code == 400

  async def test_returns_400_for_an_unsupported_currency(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(URL, json={"currency": "JPY"})).status_code == 400

  async def test_returns_404_when_the_order_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(URL, json={"notes": "x"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_FOUND"

  async def test_returns_409_sales_order_not_editable_for_a_completed_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user, status="completed")
    res = await client.patch(URL, json={"notes": "x"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_EDITABLE"

  async def test_returns_409_sales_order_line_locked_when_an_invoiced_line_is_dropped(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 2)
    res = await client.patch(URL, json={"items": [{"description": "Ny rad", "quantity": 1, "unit": "st", "unit_price": 10, "vat_rate": 25}]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_LINE_LOCKED"
    assert res.json()["error"]["details"]["sales_order_item_id"] == str(ITEM_1)

  async def test_updates_the_header_and_answers_with_the_reloaded_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    res = await client.patch(URL, json={"notes": "Ring innan leverans", "invoice_marking": "PO-4711"})
    assert res.status_code == 200
    assert res.json()["data"]["notes"] == "Ring innan leverans"
    assert res.json()["data"]["delivery_progress"] == "none"
    row = await order_row(session) or {}
    assert (row["notes"], row["invoice_marking"]) == ("Ring innan leverans", "PO-4711")


# ── id-route.test.ts: DELETE /sales-orders/{id} ──────────────────────────────────────────────────────────────────


class TestDelete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "DELETE", URL)).status_code == 401

  async def test_returns_404_when_the_order_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(URL)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_FOUND"

  async def test_returns_409_for_a_confirmed_order(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, status="confirmed")
    res = await client.delete(URL)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_INVALID_STATE"
    assert res.json()["error"]["details"] == {"status": "confirmed", "action": "delete"}
    assert await order_row(session) is not None

  async def test_returns_409_sales_order_has_invoices_when_an_invoice_is_linked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user, status="cancelled")
    # A header-linked live invoice with no quantity on the order's lines.
    await insert_invoice(session, company, user.id, status="draft", customer_id=CUSTOMER, sales_order_id=ORDER)
    res = await client.delete(URL)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_HAS_INVOICES"
    assert await order_row(session) is not None

  async def test_maps_the_restrict_fk_on_delete_onto_409_sales_order_has_invoices(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # A makulerad invoice carries 0 invoiced quantity and is excluded from the header count, so the pre-checks let the
    # delete through and the FK is the authority.
    await insert_order(session, company, user, status="cancelled")
    await insert_invoice(session, company, user.id, status="cancelled", invoice_number="F-9", customer_id=CUSTOMER, sales_order_id=ORDER)
    res = await client.delete(URL)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_HAS_INVOICES"
    assert await order_row(session) is not None

  async def test_maps_the_line_level_restrict_fk_on_delete_onto_409_sales_order_line_locked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    await invoice_lines(session, company, user, ITEM_1, 2, status="cancelled")
    res = await client.delete(URL)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_LINE_LOCKED"

  async def test_hard_deletes_a_draft_with_no_invoices(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    res = await client.delete(URL)
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(ORDER), "deleted": True}
    assert await order_row(session) is None

  @pytest.mark.parametrize("status", ["draft", "cancelled"], ids=["zero_rows_confirmed_concurrently", "null_delete_result"])
  async def test_returns_409_sales_order_invalid_state_when_the_delete_matches_zero_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, status: str
  ) -> None:
    await insert_order(session, company, user, status=status)

    async def confirm_concurrently() -> None:
      await session.execute(text("UPDATE sales_orders SET status = 'confirmed' WHERE id = :id"), {"id": ORDER})

    wrap(monkeypatch, order_endpoints, "has_open_invoices", confirm_concurrently)
    res = await client.delete(URL)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_INVALID_STATE"
    assert res.json()["error"]["details"] == {"action": "delete", "reason": "status changed concurrently"}
    assert (await order_row(session) or {})["status"] == "confirmed"


# ── create-invoice.test.ts ───────────────────────────────────────────────────────────────────────────────────────


def create_invoice(client: httpx.AsyncClient, body: Any = None) -> Any:
  return client.post(f"{URL}/create-invoice", json=body if body is not None else {})


class TestCreateInvoice:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", f"{URL}/create-invoice", json={})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await create_invoice(client)).status_code == 403

  async def test_returns_400_for_a_picked_line_with_quantity_0(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await create_invoice(client, {"lines": [{"sales_order_item_id": str(ITEM_1), "quantity": 0}]})).status_code == 400

  async def test_returns_400_for_an_unknown_mode(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await create_invoice(client, {"mode": "everything"})).status_code == 400

  async def test_returns_404_when_the_order_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await create_invoice(client)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_FOUND"

  async def test_returns_409_sales_order_invalid_state_for_a_draft_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    res = await create_invoice(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_INVALID_STATE"

  async def test_returns_409_sales_order_over_invoiced_for_a_pick_above_the_remaining_quantity(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 7)
    res = await create_invoice(client, {"lines": [{"sales_order_item_id": str(ITEM_1), "quantity": 4}]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_OVER_INVOICED"
    assert (res.json()["error"]["details"]["remaining_qty"], res.json()["error"]["details"]["requested_qty"]) == (3, 4)

  async def test_returns_409_sales_order_nothing_to_invoice_when_everything_is_invoiced(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 10)
    # The completion trigger moved the order to completed; the TS's fixture kept it confirmed (the state between the
    # last line and the trigger's refresh).
    await session.execute(text("UPDATE sales_orders SET status = 'confirmed' WHERE id = :id"), {"id": ORDER})
    res = await create_invoice(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_NOTHING_TO_INVOICE"

  async def test_creates_the_draft_links_it_to_the_order_and_answers_201_with_invoice_id(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)
    await upsert_settings(session, company, user.id, vat_registered=True)
    emitted: list[Any] = []
    real = event_bus.emit

    async def emit(evt: Any, **kwargs: Any) -> Any:
      emitted.append(evt.type)
      return await real(evt, **kwargs)

    monkeypatch.setattr(event_bus, "emit", emit)
    res = await create_invoice(client, {"invoice_date": "2026-09-02"})
    assert res.status_code == 201
    body = res.json()
    invoice_id = body["invoice_id"]
    assert body["data"]["invoice"]["id"] == invoice_id
    assert body["data"]["order"]["invoicing_progress"] == "full"
    invoice = (await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": invoice_id})).mappings().one()
    assert (invoice["sales_order_id"], invoice["invoice_number"], invoice["status"], invoice["document_type"]) == (ORDER, None, "draft", "invoice")
    item = (await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :id"), {"id": invoice_id})).mappings().one()
    assert item["sales_order_item_id"] == ITEM_1
    assert emitted == ["invoice.created"]

  async def test_rolls_the_draft_back_and_answers_409_when_the_over_invoice_trigger_fires(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)
    await upsert_settings(session, company, user.id, vat_registered=True)

    async def invoice_concurrently() -> None:
      await invoice_lines(session, company, user, ITEM_1, 10)

    wrap(monkeypatch, build_invoice_write, "build_invoice_write_data", invoice_concurrently)
    res = await create_invoice(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_OVER_INVOICED"
    assert await session.scalar(text("SELECT count(*) FROM invoices WHERE sales_order_id = :o"), {"o": ORDER}) == 0


# ── deliver.test.ts ──────────────────────────────────────────────────────────────────────────────────────────────


def deliver(client: httpx.AsyncClient, body: Any) -> Any:
  return client.post(f"{URL}/deliver", json=body)


ONE = {"lines": [{"sales_order_item_id": str(ITEM_1), "delivered_qty": 1}]}


class TestDeliver:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", f"{URL}/deliver", json=ONE)).status_code == 401

  async def test_returns_400_for_an_empty_lines_array(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await deliver(client, {"lines": []})).status_code == 400

  async def test_returns_400_for_a_negative_delivered_quantity(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await deliver(client, {"lines": [{"sales_order_item_id": str(ITEM_1), "delivered_qty": -1}]})).status_code == 400

  async def test_returns_400_for_a_malformed_delivery_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await deliver(client, {"delivery_date": "02/09/2026", **ONE})).status_code == 400

  async def test_returns_404_when_the_order_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await deliver(client, ONE)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_FOUND"

  async def test_returns_409_sales_order_invalid_state_for_a_draft_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    res = await deliver(client, ONE)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_INVALID_STATE"

  async def test_returns_400_sales_order_over_delivered_when_delivering_more_than_ordered(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    res = await deliver(client, {"lines": [{"sales_order_item_id": str(ITEM_1), "delivered_qty": 11}]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SALES_ORDER_OVER_DELIVERED"
    assert (res.json()["error"]["details"]["quantity"], res.json()["error"]["details"]["delivered_qty"]) == (10, 11)
    assert await session.scalar(text("SELECT delivered_qty FROM sales_order_items WHERE id = :id"), {"id": ITEM_1}) == 0

  async def test_returns_409_sales_order_invalid_state_when_the_line_moved_concurrently(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user, 0)

    async def deliver_concurrently() -> None:
      await session.execute(text("UPDATE sales_order_items SET delivered_qty = 2 WHERE id = :id"), {"id": ITEM_1})

    wrap(monkeypatch, register_delivery, "load_sales_order", deliver_concurrently)
    res = await deliver(client, {"delivery_date": "2026-09-02", "lines": [{"sales_order_item_id": str(ITEM_1), "delivered_qty": 6}]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_INVALID_STATE"
    assert res.json()["error"]["details"]["action"] == "deliver"
    assert res.json()["error"]["details"]["sales_order_item_id"] == str(ITEM_1)
    assert (await order_row(session) or {})["last_delivery_date"] is None

  async def test_registers_the_delivery_and_answers_with_the_reloaded_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user, 0)
    res = await deliver(client, {"delivery_date": "2026-09-02", "lines": [{"sales_order_item_id": str(ITEM_1), "delivered_qty": 6}]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["last_delivery_date"] == "2026-09-02"
    assert data["delivery_progress"] == "partial"
    assert data["items"][0]["delivered_qty"] == 6
    # The increased line gets the delivery date as its own last_delivery_date.
    assert data["items"][0]["last_delivery_date"] == "2026-09-02"


# ── transition.test.ts ───────────────────────────────────────────────────────────────────────────────────────────


def transition(client: httpx.AsyncClient, body: Any) -> Any:
  return client.post(f"{URL}/transition", json=body)


class TestTransition:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", f"{URL}/transition", json={"action": "confirm"})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await transition(client, {"action": "confirm"})).status_code == 403

  async def test_returns_400_for_an_unknown_action(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await transition(client, {"action": "ship"})).status_code == 400

  async def test_returns_400_for_a_missing_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await transition(client, {})).status_code == 400

  async def test_returns_404_when_the_order_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await transition(client, {"action": "confirm"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALES_ORDER_NOT_FOUND"

  async def test_returns_409_sales_order_invalid_state_for_confirm_on_a_confirmed_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user, status="confirmed")
    res = await transition(client, {"action": "confirm"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_INVALID_STATE"
    assert res.json()["error"]["details"] == {"status": "confirmed", "action": "confirm"}

  async def test_returns_409_sales_order_has_invoices_for_cancel_with_a_linked_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 1)
    res = await transition(client, {"action": "cancel"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_HAS_INVOICES"
    assert (await order_row(session) or {})["status"] == "confirmed"

  async def test_confirms_a_draft_and_answers_with_the_reloaded_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    res = await transition(client, {"action": "confirm"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["status"] == "confirmed"
    assert data["confirmed_at"]
    assert data["delivery_progress"] == "none"
    assert (await order_row(session) or {})["status"] == "confirmed"
