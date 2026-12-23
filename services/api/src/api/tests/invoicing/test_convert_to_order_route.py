"""Port of src/app/api/invoices/[id]/convert-to-order/__tests__/route.test.ts (21): POST /invoices/{id}/convert-to-order.

The TS queued each Supabase answer; here the source proforma/quote, its lines, the customer and the competing rows
are inserted, and the service (api.sales_orders.convert) runs against them. The TS's "queued answer" of a race
(a live order or converted invoice appearing after the pre-check, the CAS update matching nothing) is produced by
wrapping create_sales_order so the competing write lands between the pre-checks and the insert / the mark.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.sales_orders import convert as convert_module
from api.sales_orders import write as write_module
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, set_role, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE = UUID("f1000000-0000-4000-8000-000000000001")
CUSTOMER = UUID("c1000000-0000-4000-8000-000000000001")
PRODUCT_ITEM = UUID("e2000000-0000-4000-8000-000000000001")
TEXT_ITEM = UUID("e2000000-0000-4000-8000-000000000002")


async def insert_item(session: AsyncSession, invoice_id: UUID, **columns: Any) -> UUID:
  values: dict[str, Any] = {"id": uuid4(), "invoice_id": invoice_id, "description": "Rad", "quantity": 1, "unit_price": 0, "line_total": 0, **columns}
  if "dimensions" in values:
    values["dimensions"] = json.dumps(values["dimensions"])
  cols = ", ".join(values)
  params = ", ".join(f"CAST(:{k} AS jsonb)" if k == "dimensions" else f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO invoice_items ({cols}) VALUES ({params})"), values)
  return values["id"]


async def seed_source(session: AsyncSession, company: UUID, user: User, *, product: dict[str, Any] | None = None, **invoice: Any) -> UUID:
  """makeProforma: a sent proforma P-2026001 to Testbrand AB with a text row (sort 1) and a 10 h x 100 product row (sort 0)."""
  await upsert_settings(session, company, user.id, next_sales_order_number=1)
  if not await session.scalar(text("SELECT 1 FROM customers WHERE id = :id"), {"id": CUSTOMER}):
    await insert_customer(session, company, user.id, "Testbrand AB", id=CUSTOMER, customer_type="swedish_business", email="test@testbrand.example")
  columns: dict[str, Any] = {
    "id": INVOICE,
    "customer_id": CUSTOMER,
    "document_type": "proforma",
    "status": "sent",
    "invoice_number": "P-2026001",
    "your_reference": "Anna",
    "invoice_marking": "PO-4711",
    "notes": "Enligt offert",
    **invoice,
  }
  invoice_id = await insert_invoice(session, company, user.id, **columns)
  await insert_item(session, invoice_id, id=TEXT_ITEM, sort_order=1, line_type="text", description="Tack för förtroendet", quantity=0, unit=None, vat_rate=0)
  await insert_item(
    session,
    invoice_id,
    **{
      "id": PRODUCT_ITEM,
      "sort_order": 0,
      "line_type": "product",
      "description": "Konsulttimme",
      "quantity": 10,
      "unit": "h",
      "unit_price": 100,
      "line_total": 1000,
      "vat_rate": 25,
      "revenue_account": "3011",
      "dimensions": {"project": "P1"},
      **(product or {}),
    },
  )
  return invoice_id


async def seed_quote(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> UUID:
  return await seed_source(
    session,
    company,
    user,
    **{
      "document_type": "quote",
      "invoice_number": "OF-003",
      "valid_until": date(2026, 6, 30),
      "due_date": date(2026, 6, 30),
      "quote_status": "open",
      "quote_decided_at": None,
      **overrides,
    },
  )


async def orders(session: AsyncSession) -> list[dict[str, Any]]:
  return [
    dict(r) for r in (await session.execute(text("SELECT * FROM sales_orders WHERE source_invoice_id = :id ORDER BY created_at"), {"id": INVOICE})).mappings()
  ]


async def order_items(session: AsyncSession, order_id: Any) -> list[dict[str, Any]]:
  return [
    dict(r)
    for r in (await session.execute(text("SELECT * FROM sales_order_items WHERE sales_order_id = :id ORDER BY sort_order"), {"id": order_id})).mappings()
  ]


async def live_order(session: AsyncSession, company: UUID, user: User, status: str = "draft") -> None:
  await session.execute(
    text("INSERT INTO sales_orders (company_id, user_id, customer_id, status, source_invoice_id) VALUES (:c, :u, :cu, :s, :src)"),
    {"c": company, "u": user.id, "cu": CUSTOMER, "s": status, "src": INVOICE},
  )


def race_before_insert(monkeypatch: pytest.MonkeyPatch, competing: Any) -> None:
  """The competing write lands after the pre-checks, right before the header insert."""
  real = write_module.create_sales_order

  async def wrapped(session: AsyncSession, **kwargs: Any) -> Any:
    await competing(session)
    return await real(session, **kwargs)

  monkeypatch.setattr(convert_module.write, "create_sales_order", wrapped)


def race_before_mark(monkeypatch: pytest.MonkeyPatch, competing: Any) -> None:
  """The competing write lands after the order was created, right before the source's compare-and-set."""
  real = write_module.create_sales_order

  async def wrapped(session: AsyncSession, **kwargs: Any) -> Any:
    created = await real(session, **kwargs)
    await competing(session)
    return created

  monkeypatch.setattr(convert_module.write, "create_sales_order", wrapped)


async def post(client: httpx.AsyncClient) -> httpx.Response:
  return await client.post(f"/invoices/{INVOICE}/convert-to-order")


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", f"/invoices/{INVOICE}/convert-to-order")).status_code == 401


async def test_returns_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed_source(session, company, user)
  await set_role(session, company, user.id, "viewer")
  assert (await post(client)).status_code == 403
  assert await orders(session) == []


async def test_returns_404_when_the_invoice_is_missing(client: httpx.AsyncClient, company: UUID) -> None:
  res = await post(client)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"


async def test_returns_400_source_not_proforma_for_a_real_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed_source(session, company, user, document_type="invoice", invoice_number="F001")
  res = await post(client)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_NOT_PROFORMA"
  assert await orders(session) == []


async def test_returns_409_already_converted_for_a_cancelled_proforma(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed_source(session, company, user, status="cancelled")
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"


async def test_returns_409_already_converted_when_an_order_already_points_at_the_proforma(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed_source(session, company, user)
  await live_order(session, company, user)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"
  assert len(await orders(session)) == 1


async def test_returns_409_customer_missing_for_a_proforma_without_customer(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed_source(session, company, user, customer_id=None)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SALES_ORDER_CUSTOMER_MISSING"


async def test_returns_400_unsupported_lines_for_a_rot_line(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed_source(session, company, user, product={"deduction_type": "rot", "labor_hours": 8, "work_type": "BYGG"})
  res = await post(client)
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SALES_ORDER_SOURCE_UNSUPPORTED_LINES"
  assert error["details"]["lines"] == [{"invoice_item_id": str(PRODUCT_ITEM), "deduction_type": "rot", "accrual": False, "quantity": 10}]
  # Refused before any insert or update.
  assert await orders(session) == []
  assert (await invoice_row(session, INVOICE))["status"] == "sent"


async def test_returns_400_unsupported_lines_for_a_negative_quantity_line(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice_id = await seed_source(session, company, user)
  third = await insert_item(
    session, invoice_id, sort_order=2, line_type="product", description="Rabatt", quantity=-1, unit="h", unit_price=200, line_total=-200, vat_rate=25
  )
  res = await post(client)
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SALES_ORDER_SOURCE_UNSUPPORTED_LINES"
  assert error["details"]["lines"] == [{"invoice_item_id": str(third), "deduction_type": None, "accrual": False, "quantity": -1}]
  assert await orders(session) == []


async def test_returns_400_unsupported_lines_for_a_periodised_line(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed_source(
    session,
    company,
    user,
    product={"accrual_period_start": date(2026, 9, 1), "accrual_period_end": date(2027, 8, 31), "accrual_balance_account": "2990"},
  )
  res = await post(client)
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SALES_ORDER_SOURCE_UNSUPPORTED_LINES"
  assert error["details"]["lines"][0]["deduction_type"] is None
  assert error["details"]["lines"][0]["accrual"] is True
  assert await orders(session) == []


async def test_does_not_treat_a_text_row_as_unsupported(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice_id = await seed_source(session, company, user)
  await session.execute(text("UPDATE invoice_items SET quantity = -1 WHERE id = :id"), {"id": TEXT_ITEM})
  res = await post(client)
  assert res.status_code == 201
  [order] = await orders(session)
  lines = await order_items(session, order["id"])
  assert lines[1]["line_type"] == "text"
  assert lines[1]["quantity"] == 0
  assert invoice_id == INVOICE


async def test_creates_a_draft_order_from_the_proforma_cancels_it_and_answers_201(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed_source(session, company, user)
  res = await post(client)
  assert res.status_code == 201
  body = res.json()
  [order] = await orders(session)
  assert body["sales_order_id"] == str(order["id"])
  assert body["data"]["id"] == str(order["id"])
  assert body["data"]["source_invoice_id"] == str(INVOICE)
  assert body["data"]["status"] == "draft"
  assert body["data"]["order_number"] == "OR-1"

  assert order["customer_id"] == CUSTOMER
  assert order["currency"] == "SEK"
  assert order["your_reference"] == "Anna"
  assert order["notes"] == "Enligt offert"
  # The buyer's Märkning travels with the agreement.
  assert order["invoice_marking"] == "PO-4711"
  assert (order["subtotal"], order["vat_amount"], order["total"]) == (Decimal(1000), Decimal(250), Decimal(1250))
  # Lines copied in proforma sort order: product first, text row second.
  lines = await order_items(session, order["id"])
  assert len(lines) == 2
  product, text_row = lines
  assert (product["sort_order"], product["line_type"], product["description"], product["quantity"], product["unit"]) == (0, "product", "Konsulttimme", 10, "h")
  assert product["revenue_account"] == "3011"
  assert product["dimensions"] == {"project": "P1"}
  assert product["line_total"] == 1000
  assert (text_row["sort_order"], text_row["line_type"], text_row["quantity"], text_row["line_total"]) == (1, "text", 0, 0)

  assert (await invoice_row(session, INVOICE))["status"] == "cancelled"


class TestQuoteSources:
  async def test_returns_409_quote_declined(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_quote(session, company, user, quote_status="declined")
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_CONVERT_QUOTE_DECLINED"
    assert await orders(session) == []

  async def test_returns_409_already_converted_when_a_live_order_points_at_the_quote(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_quote(session, company, user, quote_status="accepted")
    await live_order(session, company, user)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"

  async def test_a_cancelled_order_frees_the_quote(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # The count excludes cancelled rows (the TS's `.neq('status', 'cancelled')` on the head count).
    await seed_quote(session, company, user, quote_status="accepted")
    await live_order(session, company, user, status="cancelled")
    res = await post(client)
    assert res.status_code == 201

  async def test_returns_409_quote_already_invoiced_when_a_live_invoice_was_converted_from_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_quote(session, company, user, quote_status="accepted")
    await insert_invoice(session, company, user.id, customer_id=CUSTOMER, status="draft", converted_from_id=INVOICE)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_INVOICED"
    assert await orders(session) == []

  async def test_creates_a_draft_order_from_an_open_quote_and_marks_it_accepted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_quote(session, company, user)
    res = await post(client)
    assert res.status_code == 201
    body = res.json()
    [order] = await orders(session)
    assert body["sales_order_id"] == str(order["id"])
    assert body["data"]["source_invoice_id"] == str(INVOICE)
    assert order["customer_id"] == CUSTOMER
    assert order["total"] == Decimal(1250)
    assert order["invoice_marking"] == "PO-4711"
    # The quote is the customer's accepted agreement: accepted with a decision time, never cancelled.
    quote = await invoice_row(session, INVOICE)
    assert quote["quote_status"] == "accepted"
    assert quote["quote_decided_at"] is not None
    assert quote["status"] == "sent"

  async def test_keeps_the_original_decision_timestamp(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    from datetime import UTC, datetime

    decided = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    await seed_quote(session, company, user, quote_status="accepted", quote_decided_at=decided)
    res = await post(client)
    assert res.status_code == 201
    quote = await invoice_row(session, INVOICE)
    assert quote["quote_status"] == "accepted"
    assert quote["quote_decided_at"] == decided

  async def test_maps_the_one_live_order_index_violation_to_409_already_converted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed_quote(session, company, user, quote_status="accepted")

    async def competing(s: AsyncSession) -> None:
      await live_order(s, company, user)

    race_before_insert(monkeypatch, competing)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"
    assert len(await orders(session)) == 1

  async def test_maps_the_source_guard_trigger_to_409_quote_already_invoiced(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed_quote(session, company, user, quote_status="accepted")

    async def competing(s: AsyncSession) -> None:
      await insert_invoice(s, company, user.id, customer_id=CUSTOMER, status="draft", converted_from_id=INVOICE)

    race_before_insert(monkeypatch, competing)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_INVOICED"
    assert await orders(session) == []

  async def test_removes_the_fresh_order_when_the_quote_was_decided_concurrently(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed_quote(session, company, user)

    async def competing(s: AsyncSession) -> None:
      await s.execute(text("UPDATE invoices SET quote_status = 'declined' WHERE id = :id"), {"id": INVOICE})

    race_before_mark(monkeypatch, competing)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"
    assert await orders(session) == []


async def test_removes_the_fresh_order_when_the_proforma_was_converted_concurrently(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed_source(session, company, user)

  async def competing(s: AsyncSession) -> None:
    await s.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": INVOICE})

  race_before_mark(monkeypatch, competing)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SALES_ORDER_SOURCE_ALREADY_CONVERTED"
  assert await orders(session) == []
