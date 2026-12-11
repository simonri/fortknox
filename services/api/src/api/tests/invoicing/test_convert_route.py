"""Port of src/app/api/invoices/[id]/convert/__tests__/route.test.ts (16): POST /invoices/{id}/convert.

The sources are inserted rows and the conversion runs against the database (api.invoices.convert_to_invoice). The
TS's queued `{ error }` steps are statements the database refuses (`refuse`, a temporary trigger); its races are
reproduced in the window they describe: inside the rate fetch of a foreign source (after the pre-checks, before the
insert) or just before the items insert (after the source was read). "Does not advance the F-series" is the
company_settings counter itself.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.currency import riksbanken
from api.events.bus import event_bus
from api.invoices import convert_to_invoice
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, refuse, upsert_settings
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SOURCE_ID = UUID("0c2b6d0a-1e7f-4f7a-8f33-6a2d9b1c4e01")


async def seed(session: AsyncSession, company: UUID, user: User, *, terms: int | None = None, **overrides: Any) -> UUID:
  """baseProforma: a SEK draft proforma with one 10 000 kr line, the counter at F001."""
  await upsert_settings(session, company, user.id, invoice_prefix="F", next_invoice_number=1)
  customer = await insert_customer(session, company, user.id, default_payment_terms=terms)
  values: dict[str, Any] = {"id": SOURCE_ID, "document_type": "proforma", "status": "draft", "invoice_number": "PF-001", "moms_ruta": "10"}
  await insert_invoice(session, company, user.id, customer_id=customer, **{**values, **overrides})
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Konsultation', 10, 'tim', 1000, 10000, 25, 2500)
    """),
    {"i": SOURCE_ID},
  )
  return SOURCE_ID


def quote(**overrides: Any) -> dict[str, Any]:
  return {"document_type": "quote", "status": "sent", "invoice_number": "OF-003", "valid_until": date(2026, 6, 30), "quote_status": "open", **overrides}


async def counter(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one()


async def converted(session: AsyncSession) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoices WHERE converted_from_id = :s ORDER BY created_at"), {"s": SOURCE_ID})
  return [dict(r) for r in rows.mappings()]


def post(client: httpx.AsyncClient, source_id: Any = SOURCE_ID) -> Any:
  return client.post(f"/invoices/{source_id}/convert")


class RateFake:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.rate: dict[str, Any] | None = {"currency": "EUR", "rate": Decimal("11.45"), "date": "2026-07-28"}
    self.calls: list[tuple[Any, ...]] = []
    self.during: Any = None

    async def fetch(currency: str, day: str | None = None, session: AsyncSession | None = None) -> Any:
      self.calls.append((currency, day, session))
      if self.during is not None:
        await self.during(session)
      return self.rate

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> RateFake:
  return RateFake(monkeypatch)


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", f"/invoices/{SOURCE_ID}/convert")).status_code == 401


async def test_returns_404_when_proforma_not_found(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await post(client)).status_code == 404


async def test_returns_400_when_invoice_is_not_a_proforma(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user, document_type="invoice", invoice_number=None)
  res = await post(client)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_CONVERT_NOT_CONVERTIBLE"


async def test_does_not_advance_the_f_series_counter_when_items_insert_fails(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company, user)
  async with refuse(session, "invoice_items", "INSERT", "items insert failed"):
    res = await post(client)
  assert res.status_code == 500
  assert await counter(session, company) == 1
  # The orphan invoice is gone and the proforma untouched.
  assert await converted(session) == []
  assert (await invoice_row(session, SOURCE_ID))["status"] == "draft"


async def test_rolls_back_the_orphan_invoice_when_proforma_cancel_fails(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)

  # The TS's `{ message: 'cancel failed' }` carries no SQLSTATE (a trigger's RAISE would carry P0001, whose message
  # getErrorMessage shows as authored): a failure without a code, answered with the generic sentence.
  async def cancel_fails(*args: Any) -> Any:
    raise DBAPIError("UPDATE invoices", {}, Exception("cancel failed"))

  monkeypatch.setattr(convert_to_invoice, "update_source", cancel_fails)
  res = await post(client)
  assert res.status_code == 500
  assert res.json()["error"] == "Något gick fel. Försök igen, och kontakta support om det fortsätter."
  assert await converted(session) == []
  assert await counter(session, company) == 1


async def test_rolls_back_invoice_and_un_cancels_proforma_when_number_allocation_fails(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company, user)
  async with refuse(session, "company_settings", "UPDATE", "number allocation failed"):
    res = await post(client)
  assert res.status_code == 500
  assert await converted(session) == []
  assert (await invoice_row(session, SOURCE_ID))["status"] == "draft"


async def test_allocates_the_f_number_after_items_and_proforma_cancel_succeed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  emitted: list[Any] = []
  real_emit = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    emitted.append(evt.type)
    return await real_emit(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  res = await post(client)
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["invoice_number"] == "F001"
  assert data["converted_from_id"] == str(SOURCE_ID)
  assert data["due_date"] == "2026-05-31"  # the proforma's due date is carried over
  assert [(i["description"], i["line_total"], i["vat_rate"]) for i in data["items"]] == [("Konsultation", 10000, 25)]
  assert (await invoice_row(session, SOURCE_ID))["status"] == "cancelled"
  assert emitted == ["invoice.created"]


class TestQuotes:
  async def test_refuses_a_declined_quote(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await seed(session, company, user, terms=20, **quote(quote_status="declined", quote_decided_at=datetime(2026, 6, 1, tzinfo=UTC)))
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_CONVERT_QUOTE_DECLINED"
    assert await counter(session, company) == 1

  async def test_refuses_a_second_conversion_while_the_first_invoice_lives(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed(session, company, user, terms=20, **quote(quote_status="accepted", quote_decided_at=datetime(2026, 6, 1, tzinfo=UTC)))
    await insert_invoice(session, company, user.id, status="draft", converted_from_id=SOURCE_ID)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_INVOICED"
    assert await counter(session, company) == 1

  async def test_refuses_while_a_live_kundorder_was_created_from_the_quote_invoice_from_the_order_instead(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed(session, company, user, terms=20, **quote())
    await insert_sales_order(session, company, user.id)
    res = await post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_ORDERED"
    assert await converted(session) == []
    assert await counter(session, company) == 1

  async def test_creates_the_invoice_with_a_due_date_from_the_customer_terms_marks_the_quote_accepted_and_keeps_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed(session, company, user, terms=20, **quote())
    res = await post(client)
    assert res.status_code == 200
    assert res.json()["data"]["invoice_number"] == "F001"
    [inserted] = await converted(session)
    assert inserted["document_type"] == "invoice"
    assert inserted["quote_status"] is None
    assert inserted["valid_until"] is None
    assert inserted["remaining_amount"] == Decimal(12500)
    today = datetime.now(UTC).date()
    assert inserted["invoice_date"] == today
    assert inserted["due_date"] == today + timedelta(days=20)
    source = await invoice_row(session, SOURCE_ID)
    assert source["quote_status"] == "accepted"
    assert source["status"] == "sent"


class TestForeignCurrencySources:
  EUR = quote(
    invoice_number="OF-004",
    valid_until=date(2026, 8, 31),
    currency="EUR",
    exchange_rate=Decimal("11.1"),
    exchange_rate_date=date(2026, 6, 1),
    subtotal_sek=Decimal(111000),
    vat_amount_sek=Decimal(27750),
    total_sek=Decimal(138750),
  )

  async def test_books_the_converted_invoice_at_the_rate_of_the_conversion_day_not_the_quote_day(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: RateFake
  ) -> None:
    await seed(session, company, user, terms=30, **self.EUR)
    res = await post(client)
    assert res.status_code == 200
    assert rates.calls[0][0] == "EUR"
    assert rates.calls[0][1] == datetime.now(UTC).date().isoformat()
    [inserted] = await converted(session)
    assert inserted["exchange_rate"] == Decimal("11.45")
    assert inserted["exchange_rate_date"] == date(2026, 7, 28)
    assert inserted["subtotal_sek"] == Decimal(114500)
    assert inserted["vat_amount_sek"] == Decimal(28625)
    assert inserted["total_sek"] == Decimal(143125)

  async def test_fails_closed_before_inserting_anything_when_no_rate_can_be_fetched(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: RateFake
  ) -> None:
    rates.rate = None
    await seed(session, company, user, terms=30, **self.EUR)
    res = await post(client)
    assert res.status_code == 500
    assert await converted(session) == []
    assert await counter(session, company) == 1


async def insert_sales_order(session: AsyncSession, company: UUID, user_id: UUID) -> None:
  customer = (await invoice_row(session, SOURCE_ID))["customer_id"]
  await session.execute(
    text("""
      INSERT INTO sales_orders (id, company_id, user_id, customer_id, order_number, order_date, status, source_invoice_id)
      VALUES (:id, :c, :u, :cu, 'KO-001', '2026-05-01', 'draft', :q)
    """),
    {"id": uuid4(), "c": company, "u": user_id, "cu": customer, "q": SOURCE_ID},
  )


@behind_pin("files", "src/app/api/invoices/[id]/convert/__tests__/route.test.ts", "the one-live-conversion index changed at the pin")
async def test_maps_the_one_live_conversion_unique_index_violation_to_invoice_quote_already_invoiced(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: RateFake
) -> None:
  await seed(session, company, user, terms=30, **TestForeignCurrencySources.EUR)

  async def concurrent_conversion(s: AsyncSession) -> None:
    # The existence check passed; a concurrent conversion lands before this insert.
    await insert_invoice(s, company, user.id, status="draft", converted_from_id=SOURCE_ID)

  rates.during = concurrent_conversion
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_INVOICED"
  assert await counter(session, company) == 1


async def test_maps_the_converted_source_guard_trigger_a_kundorder_went_live_meanwhile_to_invoice_quote_already_ordered(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rates: RateFake
) -> None:
  await seed(
    session, company, user, terms=30, **{**TestForeignCurrencySources.EUR, "quote_status": "accepted", "quote_decided_at": datetime(2026, 6, 1, tzinfo=UTC)}
  )

  async def order_goes_live(s: AsyncSession) -> None:
    await insert_sales_order(s, company, user.id)

  rates.during = order_goes_live
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_ORDERED"
  assert await counter(session, company) == 1


async def test_removes_the_orphan_invoice_and_refuses_when_the_proforma_was_cancelled_concurrently_0_row_compare_and_set(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  real = convert_to_invoice.insert_items

  async def cancelled_meanwhile(s: AsyncSession, invoice_id: UUID, items: list[dict[str, Any]]) -> None:
    await s.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :s"), {"s": SOURCE_ID})
    await real(s, invoice_id, items)

  monkeypatch.setattr(convert_to_invoice, "insert_items", cancelled_meanwhile)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_CONVERT_SOURCE_CHANGED"
  assert await counter(session, company) == 1
  assert await converted(session) == []
