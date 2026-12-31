"""Port of src/app/api/webshop-orders/__tests__/create-invoice.test.ts (44), through the route: the draft, its lines, the
customer and the order's link are read back, and the shared write path runs for real."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.dates import today_iso_stockholm
from api.events.bus import event_bus
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_transaction, scalar
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.salary.conftest import as_viewer, refuse
from api.tests.webshops.conftest import row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import create_invoice
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMAIL = "kund@example.se"
UNPAID = {
  "is_paid": False,
  "paid_date": None,
  "customer_name": "Test Person",
  "customer_company": "Testbolaget AB",
  "customer_email": EMAIL,
  "customer_orgnr": "556677-8899",
}
SHOPIFY = {"platform": "shopify", "is_paid": False, "paid_date": None, "customer_country": "DK"}


class Shop:
  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    self.client, self.session, self.company, self.user = client, session, company, user

  async def order(self, **overrides: Any) -> UUID:
    return await insert_order(self.session, self.company, self.user, **{**UNPAID, **overrides})

  async def shopify_order(self) -> UUID:
    return await insert_order(self.session, self.company, self.user, **SHOPIFY)

  async def customer(self, name: str = "Testbolaget AB", **columns: Any) -> UUID:
    values = {"email": EMAIL, "customer_type": "swedish_business", "default_payment_terms": 30, **columns}
    return await insert_customer(self.session, self.company, self.user.id, name, **values)

  async def create(self, order_id: Any, **body: Any) -> httpx.Response:
    return await self.client.post(f"/webshop-orders/{order_id}/create-invoice", json=body)

  async def created(self, order_id: Any, **body: Any) -> dict[str, Any]:
    """The draft invoice of a conversion that succeeds, linked from its order."""
    response = await self.create(order_id, **body)
    assert response.status_code == 200, response.text
    invoice = await row(self.session, "invoices", response.json()["invoice_id"])
    assert (await row(self.session, "webshop_orders", order_id))["invoice_id"] == invoice["id"]
    return invoice

  async def customer_of(self, invoice: dict[str, Any]) -> dict[str, Any]:
    return await row(self.session, "customers", invoice["customer_id"])

  async def items(self, invoice: dict[str, Any]) -> list[Any]:
    return list(
      await self.session.execute(
        text("SELECT description, quantity, unit_price, vat_rate, line_total FROM invoice_items WHERE invoice_id = :i ORDER BY sort_order"),
        {"i": invoice["id"]},
      )
    )

  async def count(self, table: str) -> int:
    return await scalar(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=self.company)


@pytest.fixture
def shop(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> Shop:
  return Shop(client, session, company, user)


def at(monkeypatch: pytest.MonkeyPatch, instant: str) -> None:
  now = datetime.fromisoformat(instant)
  monkeypatch.setattr(create_invoice, "today_iso_stockholm", lambda: today_iso_stockholm(now))


def refusal(response: httpx.Response, status: int, code: str) -> None:
  assert (response.status_code, response.json()["error"]["code"]) == (status, code)


class TestGuards:
  async def test_401_when_not_authenticated(self, app: FastAPI, shop: Shop) -> None:
    assert (await anonymous(app, "POST", f"/webshop-orders/{await shop.order()}/create-invoice", json={})).status_code == 401

  async def test_403_for_a_viewer(self, shop: Shop) -> None:
    order = await shop.order()
    await as_viewer(shop.session, shop.company, shop.user)
    assert (await shop.create(order)).status_code == 403
    assert await shop.count("invoices") == 0

  async def test_404_when_the_order_is_missing(self, shop: Shop) -> None:
    for order_id in (uuid4(), "order-1"):
      refusal(await shop.create(order_id), 404, "WEBSHOP_ORDER_NOT_FOUND")

  async def test_409_when_already_invoiced(self, shop: Shop) -> None:
    invoice = await insert_invoice(shop.session, shop.company, shop.user.id)
    refusal(await shop.create(await shop.order(invoice_id=invoice)), 409, "WEBSHOP_ORDER_ALREADY_INVOICED")

  async def test_409_when_already_booked(self, shop: Shop) -> None:
    period = await insert_period(shop.session, shop.company, shop.user.id)
    entry, _ = await insert_entry(shop.session, shop.company, shop.user.id, period, [("1930", 500, 0), ("3001", 0, 500)])
    refusal(await shop.create(await shop.order(journal_entry_id=entry)), 409, "WEBSHOP_ORDER_ALREADY_BOOKED")

  @pytest.mark.parametrize(("voided", "code"), [(False, "WEBSHOP_ORDER_MANUALLY_BOOKED"), (True, "WEBSHOP_ORDER_VOIDED")])
  async def test_409_when_marked_as_booked_outside_or_voided(self, shop: Shop, voided: bool, code: str) -> None:
    refusal(await shop.create(await shop.order(manually_booked_at=datetime(2026, 8, 1, tzinfo=UTC), manually_voided=voided)), 409, code)

  async def test_refuses_refund_rows(self, shop: Shop) -> None:
    refund = await shop.order(row_type="refund", parent_order_id=await shop.order())
    refusal(await shop.create(refund), 409, "WEBSHOP_ORDER_REFUND_NOT_CONVERTIBLE")

  async def test_422_when_the_order_carries_no_customer_data_and_none_is_chosen(self, shop: Shop) -> None:
    order = await shop.order(customer_name=None, customer_company=None, customer_email=None)
    refusal(await shop.create(order), 422, "WEBSHOP_ORDER_CREATE_INVOICE_MISSING_CUSTOMER")

  async def test_the_legacy_feed_transaction_locks_until_it_is_ignored(self, shop: Shop) -> None:
    transaction = await insert_transaction(shop.session, shop.company, shop.user.id, amount=500)
    order = await shop.order(legacy_transaction_id=transaction)
    refusal(await shop.create(order), 409, "WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN")
    assert await shop.count("invoices") == 0
    await shop.session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :id"), {"id": transaction})
    await shop.created(order)

  async def test_409_when_the_legacy_feed_transaction_is_booked(self, shop: Shop) -> None:
    period = await insert_period(shop.session, shop.company, shop.user.id)
    entry, _ = await insert_entry(shop.session, shop.company, shop.user.id, period, [("1930", 500, 0), ("3001", 0, 500)])
    transaction = await insert_transaction(shop.session, shop.company, shop.user.id, amount=500, journal_entry_id=entry)
    refusal(await shop.create(await shop.order(legacy_transaction_id=transaction)), 409, "WEBSHOP_ORDER_LEGACY_TRANSACTION_BOOKED")

  @pytest.mark.parametrize(
    "body",
    [
      {"customer": {"email": EMAIL}},
      {"customer": {"name": "  ", "company": ""}},
      {"customer": {"name": "Anna Andersson", "email": "inte-en-adress"}},
      {"customer": {"name": "Anna Andersson", "org_number": "556677-8899"}},
      {"paid_at_issue": "yes"},
    ],
  )
  async def test_400_on_an_invalid_body(self, shop: Shop, body: dict[str, Any]) -> None:
    assert (await shop.create(await shop.order(), **body)).status_code == 400

  async def test_404_for_a_chosen_customer_of_another_company(self, shop: Shop) -> None:
    other = await insert_company(shop.session, shop.user.id, name="Andra AB")
    customer = await insert_customer(shop.session, other, shop.user.id)
    refusal(await shop.create(await shop.order(), customer_id=str(customer)), 404, "CUSTOMER_NOT_FOUND")


class TestDraft:
  async def test_creates_an_unnumbered_draft_from_a_matched_customer_and_links_back(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    emitted: list[str] = []

    async def emit(event: Any, *, session: AsyncSession | None = None) -> None:
      emitted.append(event.type)

    monkeypatch.setattr(event_bus, "emit", emit)
    customer, order = await shop.customer(), await shop.order()
    invoice = await shop.created(order)
    assert (invoice["customer_id"], invoice["status"], invoice["invoice_number"], invoice["document_type"]) == (customer, "draft", None, "invoice")
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"], invoice["currency"]) == (400, 100, 500, "SEK")
    assert invoice["notes"] == "Webshoporder 1001 (Butiken)"
    assert [tuple(item) for item in await shop.items(invoice)] == [("Produkt A", 2, 200, 25, 400)]
    assert emitted == ["invoice.created"]

  @pytest.mark.parametrize(("reference", "expected"), [("KST 4410", "KST 4410"), (None, "Test Person")])
  async def test_the_customers_fakturareferens_wins_over_the_buyers_name(self, shop: Shop, reference: str | None, expected: str) -> None:
    # crm#1200
    await shop.customer(invoice_reference=reference)
    assert (await shop.created(await shop.order()))["your_reference"] == expected

  async def test_puts_the_customers_markning_on_the_invoice(self, shop: Shop) -> None:
    # crm#1477
    await shop.customer(invoice_marking="4500012345")
    assert (await shop.created(await shop.order()))["invoice_marking"] == "4500012345"

  async def test_collapses_non_divisible_lines_to_quantity_1_and_applies_the_single_bucket_rate(self, shop: Shop) -> None:
    await shop.customer()
    order = await shop.order(line_items=[{"name": "Produkt B", "quantity": 3, "total": 100, "total_tax": 25, "vat_rate": None}])
    # 100/3 does not divide evenly in öre: 3 x 33.33 = 99.99 would silently shrink the invoice.
    [item] = await shop.items(await shop.created(order))
    assert tuple(item) == ("Produkt B (3 st)", 1, 100, 25, 100)

  async def test_a_mixed_rate_order_never_guesses_a_lines_rate(self, shop: Shop) -> None:
    order = {
      "vat_breakdown": [{"rate": 25, "net": 100, "tax": 25}, {"rate": 12, "net": 100, "tax": 12}],
      "line_items": [{"name": "Vara", "quantity": 0.5, "total": 100, "total_tax": 0, "vat_rate": None}],
    }
    [item] = create_invoice.invoice_items_from_order(order)
    assert item == {"description": "Vara", "quantity": 0.5, "unit": "st", "unit_price": Decimal(200)}
    order["line_items"][0] |= {"quantity": 0, "vat_rate": 12}
    [item] = create_invoice.invoice_items_from_order(order)
    assert item == {"description": "Vara", "quantity": 1, "unit": "st", "unit_price": Decimal(100), "vat_rate": 12}

  async def test_an_order_without_lines_becomes_one_line(self, shop: Shop) -> None:
    await shop.customer()
    [item] = await shop.items(await shop.created(await shop.order(line_items=[])))
    assert tuple(item) == ("Order 1001", 1, 400, 25, 400)

  async def test_rolls_back_the_draft_when_the_link_back_fails(self, shop: Shop) -> None:
    await shop.customer()
    order = await shop.order()
    await refuse(shop.session, "webshop_orders", message="link failed", errcode="57014")
    assert (await shop.create(order)).status_code >= 500
    assert await shop.count("invoices") == 0

  async def test_409_and_rolls_back_when_the_order_was_taken_since_the_read(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    await shop.customer()
    order = await shop.order()
    insert_items = create_invoice.insert_invoice_items

    async def raced(*args: Any) -> None:
      await insert_items(*args)
      await shop.session.execute(text("UPDATE webshop_orders SET manually_booked_at = now() WHERE id = :id"), {"id": order})

    monkeypatch.setattr(create_invoice, "insert_invoice_items", raced)
    refusal(await shop.create(order), 409, "WEBSHOP_ORDER_ALREADY_INVOICED")
    assert await shop.count("invoices") == 0

  async def test_a_refused_line_insert_leaves_no_draft(self, shop: Shop) -> None:
    await shop.customer()
    order = await shop.order()
    await refuse(shop.session, "invoice_items", "BEFORE INSERT")
    refusal(await shop.create(order), 500, "INVOICE_CREATE_ITEMS_FAILED")
    assert await shop.count("invoices") == 0


class TestDates:
  @pytest.mark.parametrize(
    ("instant", "invoice_date", "due_date"),
    [("2026-07-01T23:30:00+00:00", date(2026, 7, 2), date(2026, 7, 12)), ("2026-01-15T23:30:00+00:00", date(2026, 1, 16), date(2026, 1, 26))],
    ids=["summer", "winter"],
  )
  async def test_the_draft_is_dated_on_the_swedish_day(
    self, shop: Shop, monkeypatch: pytest.MonkeyPatch, instant: str, invoice_date: date, due_date: date
  ) -> None:
    # accounted#18: 23:30 UTC is already the next day in Stockholm.
    at(monkeypatch, instant)
    await shop.customer(default_payment_terms=10)
    invoice = await shop.created(await shop.order())
    assert (invoice["invoice_date"], invoice["due_date"]) == (invoice_date, due_date)

  @pytest.mark.parametrize("found", [True, False])
  async def test_the_company_default_terms(self, shop: Shop, monkeypatch: pytest.MonkeyPatch, found: bool) -> None:
    # A found customer without terms, and the card of a customer the route creates.
    at(monkeypatch, "2026-08-01T10:00:00+00:00")
    await upsert_settings(shop.session, shop.company, shop.user.id, invoice_default_days=10)
    if found:
      await shop.customer(default_payment_terms=None)
    invoice = await shop.created(await shop.order())
    assert invoice["due_date"] == date(2026, 8, 11)
    assert (await shop.customer_of(invoice))["default_payment_terms"] == (None if found else 10)

  @pytest.mark.parametrize(("body", "invoice_date"), [({"paid_at_issue": True}, date(2026, 11, 20)), ({}, date(2026, 11, 27))])
  async def test_a_kontantfaktura_is_dated_the_day_the_order_was_paid(
    self, shop: Shop, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], invoice_date: date
  ) -> None:
    # crm#2322: the day Bokför books the same order; a plain Skapa faktura keeps today.
    at(monkeypatch, "2026-11-27T10:00:00+00:00")
    await shop.customer()
    order = await shop.order(is_paid=True, order_date=date(2026, 11, 19), paid_date=date(2026, 11, 20))
    assert (await shop.created(order, **body))["invoice_date"] == invoice_date

  async def test_a_kontantfaktura_refuses_an_unpaid_order_before_anything_is_written(self, shop: Shop) -> None:
    refusal(await shop.create(await shop.order(), paid_at_issue=True), 409, "WEBSHOP_ORDER_NOT_PAID")
    assert (await shop.count("invoices"), await shop.count("customers")) == (0, 0)


class TestCustomer:
  async def test_creates_a_customer_from_the_billing_data_when_none_matches(self, shop: Shop) -> None:
    order = await shop.order(customer_address_line1="Storgatan 1", customer_address_line2="Lgh 1102", customer_postal_code="111 22", customer_city="Stockholm")
    customer = await shop.customer_of(await shop.created(order))
    assert (customer["name"], customer["customer_type"], customer["contact_person"], customer["country"]) == (
      "Testbolaget AB",
      "swedish_business",
      "Test Person",
      "SE",
    )
    # The scraped orgnr must NOT land on the customer's legal field: the dialog shows it for manual review.
    assert customer["org_number"] is None
    assert [customer[c] for c in ("address_line1", "address_line2", "postal_code", "city")] == ["Storgatan 1", "Lgh 1102", "111 22", "Stockholm"]

  @pytest.mark.parametrize(("country", "expected"), [("SE", "swedish_business"), ("DE", "eu_business"), ("no", "non_eu_business")])
  async def test_classifies_a_business_order_by_its_country(self, shop: Shop, country: str, expected: str) -> None:
    customer = await shop.customer_of(await shop.created(await shop.order(customer_country=country)))
    assert (customer["customer_type"], customer["country"]) == (expected, country.upper())

  async def test_creates_the_confirmed_company_customer_with_the_person_as_contact(self, shop: Shop) -> None:
    order = await shop.shopify_order()
    invoice = await shop.created(order, customer={"name": "Anna Andersson", "company": "Kund AB", "email": EMAIL})
    customer = await shop.customer_of(invoice)
    assert [customer[c] for c in ("name", "contact_person", "email", "customer_type", "country")] == [
      "Kund AB",
      "Anna Andersson",
      EMAIL,
      "eu_business",
      "DK",
    ]
    assert invoice["your_reference"] == "Anna Andersson"
    # The order row itself never receives the contact.
    stored = await row(shop.session, "webshop_orders", order)
    assert (stored["customer_name"], stored["customer_company"], stored["customer_email"]) == (None, None, None)

  async def test_creates_a_private_customer_from_a_name_alone(self, shop: Shop) -> None:
    # Without an email nothing is looked up: a customer without one is not a match.
    await shop.customer("Annan kund", email=None)
    invoice = await shop.created(await shop.shopify_order(), customer={"name": "Anna Andersson", "company": "", "email": ""})
    customer = await shop.customer_of(invoice)
    assert [customer[c] for c in ("name", "contact_person", "email", "customer_type")] == ["Anna Andersson", None, None, "individual"]

  async def test_reuses_an_existing_customer_with_the_confirmed_email(self, shop: Shop) -> None:
    customer = await shop.customer("Kund AB")
    invoice = await shop.created(await shop.shopify_order(), customer={"name": "Anna Andersson", "email": EMAIL})
    assert (invoice["customer_id"], await shop.count("customers")) == (customer, 1)

  async def test_ignores_the_confirmed_customer_when_a_customer_id_is_chosen(self, shop: Shop) -> None:
    chosen = await shop.customer("Befintlig kund", customer_type="individual", email=None)
    await shop.customer("Annan kund")
    body = {"customer_id": str(chosen), "customer": {"name": "Anna Andersson", "email": EMAIL}}
    invoice = await shop.created(await shop.shopify_order(), **body)
    assert (invoice["customer_id"], invoice["your_reference"], await shop.count("customers")) == (chosen, None, 2)

  @pytest.mark.parametrize(
    ("email", "other"),
    [
      ("anna_b@example.se", "annaxb@example.se"),
      ("kund_50%\\x@example.se", "kundx50y\\x@example.se"),
      ("a*b@example.se", "axyzb@example.se"),
    ],
  )
  async def test_the_email_match_reads_no_wildcards(self, shop: Shop, email: str, other: str) -> None:
    bystander = await shop.customer("Annan kund", email=other)
    invoice = await shop.created(await shop.order(customer_email=email))
    assert invoice["customer_id"] != bystander
    assert (await shop.customer_of(invoice))["email"] == email

  async def test_a_needle_cut_by_the_like_cap_is_compared_again(self, shop: Shop) -> None:
    long = "a" * 210
    bystander = await shop.customer("Annan kund", email="a" * 200)
    invoice = await shop.created(await shop.order(customer_email=f"{long}@example.se"))
    assert invoice["customer_id"] != bystander

  async def test_still_reuses_a_customer_whose_email_differs_only_in_case(self, shop: Shop) -> None:
    customer = await shop.customer(email="Kund@Example.SE")
    assert (await shop.created(await shop.order()))["customer_id"] == customer

  @pytest.mark.parametrize("chosen", [True, False])
  async def test_a_matched_or_chosen_customer_keeps_its_address(self, shop: Shop, chosen: bool) -> None:
    customer = await shop.customer(address_line1="Gamla vägen 5", postal_code="222 33", city="Lund")
    before = await row(shop.session, "customers", customer)
    invoice = await shop.created(await shop.order(customer_address_line1="Storgatan 1"), **({"customer_id": str(customer)} if chosen else {}))
    assert invoice["customer_id"] == customer
    assert await row(shop.session, "customers", customer) == before

  async def test_a_refused_customer_insert_writes_nothing(self, shop: Shop) -> None:
    order = await shop.order()
    await refuse(shop.session, "customers", "BEFORE INSERT")
    refusal(await shop.create(order), 500, "WEBSHOP_ORDER_CREATE_INVOICE_CUSTOMER_FAILED")
    assert await shop.count("invoices") == 0
