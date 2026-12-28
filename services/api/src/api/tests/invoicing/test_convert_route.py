"""Port of src/app/api/invoices/[id]/convert/__tests__/route.test.ts (33): POST /invoices/{id}/convert.

The sources are inserted rows and the conversion runs against the database (api.invoices.convert_to_invoice). The
TS's queued `{ error }` steps are statements the database refuses (`refuse`, a temporary trigger); its races are
reproduced in the window they describe: inside the rate fetch of a foreign source (after the pre-checks, before the
insert) or just before the items insert (after the source was read). "Does not advance the F-series" is the
company_settings counter itself.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.dates import add_days_iso, today_iso_stockholm
from api.currency import riksbanken
from api.events.bus import event_bus
from api.invoices import convert_to_invoice
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, refuse, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SOURCE_ID = UUID("0c2b6d0a-1e7f-4f7a-8f33-6a2d9b1c4e01")


async def seed(session: AsyncSession, company: UUID, user: User, *, terms: int | None = None, card: dict[str, Any] | None = None, **overrides: Any) -> UUID:
  """baseProforma: a SEK draft proforma with one 10 000 kr line, the counter at F001; `card` is the customer's columns."""
  await upsert_settings(session, company, user.id, invoice_prefix="F", next_invoice_number=1)
  customer = await insert_customer(session, company, user.id, default_payment_terms=terms, **(card or {}))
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


def post(client: httpx.AsyncClient, source_id: Any = SOURCE_ID, body: Any = None) -> Any:
  return client.post(f"/invoices/{source_id}/convert", json=body) if body is not None else client.post(f"/invoices/{source_id}/convert")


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

  async def test_refuses_another_conversion_once_the_live_invoices_cover_the_quote(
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
    today = today_iso_stockholm()
    assert inserted["invoice_date"].isoformat() == today
    assert inserted["due_date"].isoformat() == add_days_iso(today, 20)
    source = await invoice_row(session, SOURCE_ID)
    assert source["quote_status"] == "accepted"
    assert source["status"] == "sent"

  @pytest.mark.parametrize(
    ("column", "source_value", "expected"),
    [
      ("your_reference", None, "KST 4410"),
      ("your_reference", "Anna Andersson", "Anna Andersson"),
      ("invoice_marking", None, "4500012345"),
      ("invoice_marking", "Projekt Norr", "Projekt Norr"),
    ],
    ids=[
      "takes the customer card's Fakturareferens when the quote has no Er referens",
      "keeps the quote's own Er referens over the customer card",
      "takes the customer card's Märkning when the quote has none (crm#1477)",
      "keeps the quote's own Märkning over the customer card",
    ],
  )
  async def test_reference_and_marking_come_from_the_quote_else_the_customer_card(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, column: str, source_value: str | None, expected: str
  ) -> None:
    card = {"invoice_reference": "KST 4410", "invoice_marking": "4500012345"}
    await seed(session, company, user, terms=20, card=card, **quote(**{column: source_value}))
    assert (await post(client)).status_code == 200
    [inserted] = await converted(session)
    assert inserted[column] == expected

  async def test_a_customer_without_terms_takes_the_company_default(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(convert_to_invoice, "today_iso_stockholm", lambda: "2026-07-01")
    await seed(session, company, user, **quote())
    await upsert_settings(session, company, user.id, invoice_default_days=10)
    assert (await post(client)).status_code == 200
    [inserted] = await converted(session)
    assert inserted["due_date"] == date(2026, 7, 11)

  async def test_a_customer_without_terms_refuses_on_a_failed_settings_read_instead_of_30_days(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed(session, company, user, **quote())

    async def timeout(*args: Any) -> Any:
      raise DBAPIError("SELECT", {}, Exception("timeout"))

    monkeypatch.setattr(convert_to_invoice, "load_invoice_terms", timeout)
    assert (await post(client)).status_code == 500
    assert await converted(session) == []

  @pytest.mark.parametrize(
    ("instant", "invoice_date", "due_date"),
    [
      (datetime(2026, 7, 1, 23, 30, tzinfo=UTC), date(2026, 7, 2), date(2026, 7, 22)),
      (datetime(2026, 1, 15, 23, 30, tzinfo=UTC), date(2026, 1, 16), date(2026, 2, 5)),
    ],
    ids=["summer", "winter"],
  )
  async def test_a_converted_quote_is_dated_on_the_swedish_day(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    instant: datetime,
    invoice_date: date,
    due_date: date,
  ) -> None:
    monkeypatch.setattr(convert_to_invoice, "today_iso_stockholm", lambda: today_iso_stockholm(instant))
    await seed(session, company, user, terms=20, **quote())
    assert (await post(client)).status_code == 200
    [inserted] = await converted(session)
    assert inserted["invoice_date"] == invoice_date
    assert inserted["due_date"] == due_date

  async def test_carries_each_quote_lines_text_and_article_number_onto_the_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed(session, company, user, terms=20, **quote())
    article = uuid4()
    # The article was renamed since: the invoice prints what the quote printed (crm#1084).
    await session.execute(
      text("INSERT INTO articles (id, user_id, company_id, name, article_number) VALUES (:a, :u, :c, 'Konsulttimme', 'A-999')"),
      {"a": article, "u": user.id, "c": company},
    )
    await session.execute(text("UPDATE invoice_items SET sort_order = 1 WHERE invoice_id = :i"), {"i": SOURCE_ID})
    await session.execute(
      text("""
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, article_id, article_number)
        VALUES (:i, 0, 'Consulting hour', 10, 'tim', 1000, 10000, :a, 'A-100')
      """),
      {"i": SOURCE_ID, "a": article},
    )
    res = await post(client)
    assert res.status_code == 200
    assert [(i["description"], i["article_id"], i["article_number"]) for i in res.json()["data"]["items"]] == [
      ("Consulting hour", str(article), "A-100"),
      ("Konsultation", None, None),
    ]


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
    assert rates.calls[0][1] == today_iso_stockholm()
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


async def test_maps_a_concurrent_conversion_of_the_whole_quote_to_invoice_quote_already_invoiced(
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


async def test_maps_the_unique_index_the_guard_replaced_to_invoice_quote_already_invoiced(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  # A deploy ahead of the guard's migration: the index still refuses the second live conversion.
  await seed(session, company, user, terms=30, **quote())
  await session.execute(
    text("""
      CREATE FUNCTION one_live_conversion() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'duplicate key value violates unique constraint "idx_invoices_one_live_conversion"' USING ERRCODE = '23505'; END $$
    """)
  )
  await session.execute(text("CREATE TRIGGER a_one_live_conversion BEFORE INSERT ON invoices FOR EACH ROW EXECUTE FUNCTION one_live_conversion()"))
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_ALREADY_INVOICED"
  assert await counter(session, company) == 1


class TestAQuoteInParts:
  """crm#1196: a 25 000 kr fixed-price quote billed in parts."""

  QUOTE = quote(
    invoice_number="OF-012",
    quote_status="accepted",
    quote_decided_at=datetime(2026, 6, 1, 10, tzinfo=UTC),
    subtotal=Decimal(25000),
    vat_amount=Decimal(6250),
    total=Decimal(31250),
    notes="Tack för förtroendet",
  )

  async def seed_quote(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed(session, company, user, terms=30, card={"language": "sv"}, **self.QUOTE)
    await session.execute(
      text("""
        UPDATE invoice_items SET description = 'Webbprojekt, fast pris', quantity = 1, unit = 'st', unit_price = 25000, line_total = 25000,
                                 vat_amount = 6250, revenue_account = '3041'
        WHERE invoice_id = :i
      """),
      {"i": SOURCE_ID},
    )

  async def bill_half(self, session: AsyncSession, company: UUID, user: User) -> None:
    half = await insert_invoice(session, company, user.id, converted_from_id=SOURCE_ID, subtotal=Decimal(12500), vat_amount=Decimal(3125), total=Decimal(15625))
    await session.execute(
      text("""
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount, revenue_account)
        VALUES (:i, 0, 'Webbprojekt, fast pris', 1, 'st', 12500, 12500, 25, 3125, '3041')
      """),
      {"i": half},
    )

  async def test_rejects_a_body_that_is_not_json_or_names_both_a_percent_and_an_amount_with_400(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self.seed_quote(session, company, user)
    assert (await client.post(f"/invoices/{SOURCE_ID}/convert", content="{")).status_code == 400
    for body in ({"percent": 50, "amount": 100}, {"percent": 120}, {"amount": -5}, {"share": 50}):
      res = await post(client, body=body)
      assert res.status_code == 400
      assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert await converted(session) == []

  async def test_refuses_a_part_of_a_proforma_it_converts_in_full(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await seed(session, company, user)
    res = await post(client, body={"percent": 50})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CONVERT_PART_QUOTE_ONLY"
    assert await converted(session) == []

  async def test_bills_50_percent_of_the_quote_each_line_its_share_vat_per_line_a_note_naming_the_quote(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self.seed_quote(session, company, user)
    res = await post(client, body={"percent": 50})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["invoice_number"] == "F001"
    [inserted] = await converted(session)
    keys = ("subtotal", "vat_amount", "total", "remaining_amount", "subtotal_sek", "total_sek")
    assert [inserted[k] for k in keys] == [12500, 3125, 15625, 15625, 12500, 15625]
    assert inserted["notes"] == "Delfakturering av offert OF-012: 12\u00a0500,00 av 25\u00a0000,00 SEK exkl. moms (50 %).\n\nTack för förtroendet"
    [item] = data["items"]
    assert item["description"] == "Webbprojekt, fast pris"
    assert [item[k] for k in ("quantity", "unit_price", "line_total", "vat_rate", "vat_amount", "revenue_account")] == [1, 12500, 12500, 25, 3125, "3041"]

  async def test_bills_what_remains_when_called_without_a_body_after_a_part_and_says_what_came_before(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self.seed_quote(session, company, user)
    await self.bill_half(session, company, user)
    res = await post(client)
    assert res.status_code == 200
    data = res.json()["data"]
    assert [data[k] for k in ("subtotal", "vat_amount", "total")] == [12500, 3125, 15625]
    assert "Tidigare fakturerat: 12\u00a0500,00 SEK." in data["notes"]

  async def test_refuses_a_part_above_what_remains_with_409_and_the_remaining_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self.seed_quote(session, company, user)
    await self.bill_half(session, company, user)
    res = await post(client, body={"amount": 15000})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_QUOTE_PART_OUT_OF_RANGE"
    assert res.json()["error"]["details"] == {"quote_subtotal": 25000, "invoiced": 12500, "remaining": 12500, "requested": 15000}
    assert len(await converted(session)) == 1

  async def test_maps_the_guard_refusing_a_part_that_a_concurrent_conversion_made_too_large(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.seed_quote(session, company, user)
    real = convert_to_invoice.load_invoice_terms

    async def concurrent_part(s: AsyncSession, *args: Any) -> int:
      await insert_invoice(s, company, user.id, converted_from_id=SOURCE_ID, subtotal=Decimal(15000), vat_amount=Decimal(3750), total=Decimal(18750))
      return await real(s, *args)

    monkeypatch.setattr(convert_to_invoice, "load_invoice_terms", concurrent_part)
    res = await post(client, body={"percent": 50})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVOICE_QUOTE_PART_OUT_OF_RANGE"
    assert await counter(session, company) == 1


async def test_a_series_that_is_behind_refuses_with_its_own_code_and_restores_the_source(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company, user)
  await insert_invoice(session, company, user.id, status="sent", invoice_number="F668")
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_NUMBER_SERIES_BEHIND"
  assert res.json()["error"]["details"] == {"prefix": "F", "highest_number": 668, "first_allowed": 669}
  assert await converted(session) == []
  assert (await invoice_row(session, SOURCE_ID))["status"] == "draft"
