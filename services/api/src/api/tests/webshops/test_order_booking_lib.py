"""Ports of src/lib/webshop-orders/__tests__/order-underlag.test.ts (18), booking-status.test.ts (24),
released-booking.test.ts (4) and ensure-accounts.test.ts (8), ported early with their modules by webshops.api.01. The
TS's fake client is the migrated database."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pypdfium2
import pytest
import pytest_asyncio
from api.common.db_error import DatabaseError
from api.common.pdf.number_text import pdf_amount
from api.models.user import User
from api.tests.fixtures.pg import insert_company, scalar
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.salary.conftest import refuse, rename_table
from api.tests.webshops.conftest import row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import booking_status, order_underlag
from api.webshop_orders.book_order import load_webshop_order, webshop_order_business_event
from api.webshop_orders.booking_lines import default_entry_date, fallback_vat_breakdown
from api.webshop_orders.ensure_accounts import ensure_country_preset_accounts, ensure_webshop_prefill_accounts
from api.webshop_orders.order_underlag import build_order_underlag_model
from api.webshop_orders.released_booking import read_company_released_webshop_bookings, read_released_webshop_bookings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

LOG = get_logger("test")
MARKED = "2026-11-20T10:00:00Z"
LINES = [("1930", 500, 0), ("3001", 0, 500)]


def make_order(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "order-1",
    "platform": "woocommerce",
    "store_scope": "butik.example.se",
    "store_label": "Butiken",
    "row_type": "order",
    "order_number": "1001",
    "status": "processing",
    "is_paid": True,
    "order_date": "2026-08-01",
    "paid_date": "2026-08-01",
    "currency": "SEK",
    "total": Decimal(500),
    "total_tax": Decimal(100),
    "total_sek": Decimal(500),
    "exchange_rate": Decimal(1),
    "vat_breakdown": [{"rate": 25, "net": 400, "tax": 100}],
    "line_items": [
      {"name": "Kaffekopp", "quantity": 2, "total": 300, "total_tax": 75, "vat_rate": 25},
      {"name": "Frakt", "quantity": 1, "total": 100, "total_tax": 25, "vat_rate": 25},
    ],
    "customer_name": "Anna Andersson",
    "customer_company": None,
    "customer_email": "anna@example.se",
    "customer_country": "SE",
    "payment_method": "swish",
    "payment_method_title": "Swish",
    "gateway_reference": "SW-123",
    "refunded_total": Decimal(0),
    "journal_entry_id": None,
    "invoice_id": None,
    "legacy_transaction_id": None,
    "manually_booked_at": None,
    "manually_voided": False,
    **overrides,
  }


def vat_rows(order: dict[str, Any]) -> list[tuple[Any, ...]]:
  return [(r.rate_label, r.net, r.tax, r.gross) for r in build_order_underlag_model(order).vat_rows]


class TestUnderlagModel:
  async def test_maps_line_items_customer_payment_method_and_per_rate_totals(self) -> None:
    model = build_order_underlag_model(make_order())
    assert (model.title, model.is_refund, model.order_number, model.platform_label, model.store_label) == (
      "Orderunderlag",
      False,
      "1001",
      "WooCommerce",
      "Butiken",
    )
    assert [(item.name, item.quantity, item.net, item.tax, item.vat_rate_label) for item in model.lines] == [
      ("Kaffekopp", 2, 300, 75, "25%"),
      ("Frakt", 1, 100, 25, "25%"),
    ]
    assert model.customer_lines == ["Anna Andersson", "anna@example.se", "Land: SE"]
    assert (model.payment_method, model.gateway_reference) == ("Swish", "SW-123")
    assert vat_rows(make_order()) == [("25%", 400, 100, 500)]
    assert (model.total_net, model.total_tax, model.total_gross) == (400, 100, 500)
    # SEK order: no conversion facts.
    assert (model.total_sek, model.exchange_rate) == (None, None)

  async def test_keeps_every_rate_on_a_multi_rate_order(self) -> None:
    breakdown = [{"rate": 25, "net": 200, "tax": 50}, {"rate": 12, "net": 150, "tax": 18}, {"rate": 0, "net": 38, "tax": 0}]
    order = make_order(total=Decimal(456), total_tax=Decimal(68), vat_breakdown=breakdown)
    assert vat_rows(order) == [("25%", 200, 50, 250), ("12%", 150, 18, 168), ("0%", 38, 0, 38)]
    assert build_order_underlag_model(order).total_net == 388

  async def test_rounds_ore_amounts_and_never_emits_float_drift(self) -> None:
    order = make_order(
      total=Decimal("100.30"),
      total_tax=Decimal("20.06"),
      vat_breakdown=[{"rate": 25, "net": 80.239999999, "tax": 20.060000001}],
      line_items=[{"name": "Vara", "quantity": 3, "total": 80.239999999, "total_tax": 20.060000001, "vat_rate": 25}],
    )
    model = build_order_underlag_model(order)
    assert (model.lines[0].net, model.lines[0].tax, model.total_net) == (Decimal("80.24"), Decimal("20.06"), Decimal("80.24"))
    assert vat_rows(order) == [("25%", Decimal("80.24"), Decimal("20.06"), Decimal("100.3"))]

  async def test_a_missing_customer_and_a_company_before_its_contact(self) -> None:
    nobody = make_order(customer_name=None, customer_email=None, customer_country=None)
    assert build_order_underlag_model(nobody).customer_lines == []
    assert build_order_underlag_model(make_order(customer_company="Kund AB")).customer_lines[:2] == ["Kund AB", "Anna Andersson"]

  async def test_negates_the_stored_positive_magnitudes_on_refund_rows(self) -> None:
    order = make_order(row_type="refund", total=Decimal(-500), total_tax=Decimal(-100), line_items=[])
    model = build_order_underlag_model(order)
    assert (model.title, model.is_refund, model.total_gross, model.total_net) == ("Orderunderlag: återbetalning", True, -500, -400)
    assert vat_rows(order) == [("25%", -400, -100, -500)]

  async def test_keeps_signed_buckets_as_stored_on_order_rows(self) -> None:
    breakdown = [{"rate": 25, "net": 400, "tax": 100}, {"rate": 0, "net": -100, "tax": -25}]
    assert vat_rows(make_order(total=Decimal(375), total_tax=Decimal(75), vat_breakdown=breakdown))[1] == ("0%", -100, -25, -125)

  async def test_falls_back_to_the_inferred_single_bucket(self) -> None:
    assert vat_rows(make_order(vat_breakdown=[], total=Decimal(125), total_tax=Decimal(25))) == [("25%", 100, 25, 125)]

  async def test_labels_an_unresolved_line_rate_with_a_dash(self) -> None:
    order = make_order(line_items=[{"name": "Vara", "quantity": 1, "total": 100, "total_tax": 0, "vat_rate": None}])
    assert build_order_underlag_model(order).lines[0].vat_rate_label == "-"

  async def test_carries_the_sek_conversion_facts_on_foreign_orders(self) -> None:
    model = build_order_underlag_model(make_order(currency="eur", total=Decimal(50), total_sek=Decimal("561.5"), exchange_rate=Decimal("11.23")))
    assert (model.currency, model.total_sek, model.exchange_rate) == ("EUR", Decimal("561.5"), Decimal("11.23"))

  async def test_amounts_print_an_ascii_minus_and_a_decimal_comma(self) -> None:
    assert pdf_amount(Decimal(-500)) == "-500,00"
    assert (pdf_amount(Decimal("80.24")), pdf_amount(Decimal(0))) == ("80,24", "0,00")

  async def test_names_order_and_refund_underlag_distinctly(self) -> None:
    order, refund = build_order_underlag_model(make_order()), build_order_underlag_model(make_order(row_type="refund", order_date="2026-08-05"))
    assert order_underlag.order_underlag_filename(order) == "Orderunderlag_1001_2026-08-01.pdf"
    assert order_underlag.order_underlag_filename(refund) == "Orderunderlag_aterbetalning_1001_2026-08-05.pdf"


class TestUnderlagPdf:
  async def text_of(self, session: AsyncSession, company: UUID, order: dict[str, Any]) -> str:
    rendered = await order_underlag.render_webshop_order_underlag_pdf(session, company, order)
    assert rendered.bytes.startswith(b"%PDF-")
    pages = [page.get_textpage().get_text_range() for page in pypdfium2.PdfDocument(rendered.bytes)]
    return " ".join("\n".join(pages).replace("\xa0", " ").split())

  async def test_renders_the_order_its_customer_and_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, company_name="Testbolag AB", org_number="556677-8899")
    order = make_order(currency="EUR", total=Decimal("1500.50"), total_sek=Decimal("16850.62"), exchange_rate=Decimal("11.23"))
    printed = await self.text_of(session, company, order)
    for expected in (
      "Order 1001 · Butiken (WooCommerce)",
      "Orderdatum: 2026-08-01 · Betald: 2026-08-01 · Status: processing",
      "Testbolag AB",
      "Org.nr: 556677-8899",
      "Anna Andersson",
      "Referens: SW-123",
      "Motsvarande i SEK: 16 850,62 kr (kurs 11.23)",
      "Orderrader (EUR)",
      "Kaffekopp 2 300,00 75,00 25%",
      "Totalt 1 400,50 100,00 1 500,50",
      "Sida 1 av 1",
    ):
      assert expected in printed

  async def test_renders_a_refund_without_customer_lines_or_settings(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    blank = dict.fromkeys(("customer_name", "customer_email", "customer_country", "payment_method", "payment_method_title", "gateway_reference"))
    printed = await self.text_of(session, company, make_order(row_type="refund", total=Decimal(-500), total_tax=Decimal(-100), line_items=[], **blank))
    for expected in ("återbetalning", "Uppgift saknas i ordern", "Okänd betalmetod", "Ordern saknar radspecifikation", "25% -400,00 -100,00 -500,00"):
      assert expected in printed

  async def test_the_header_repeats_on_every_page(self, session: AsyncSession, company: UUID) -> None:
    lines = [{"name": f"Vara {i}", "quantity": 1, "total": 1, "total_tax": 0, "vat_rate": 0} for i in range(80)]
    printed = await self.text_of(session, company, make_order(line_items=lines))
    pages = printed.count("Order 1001 ")
    assert pages > 1
    assert f"Sida {pages} av {pages}" in printed


def status_of(**overrides: Any) -> str:
  released = overrides.pop("released", False)
  return booking_status.webshop_order_booking_status(make_order(**overrides), released=released)


class TestBookingStatus:
  async def test_cancelled_in_store_reads_order_rows_only(self) -> None:
    assert booking_status.is_cancelled_in_store(make_order(status="cancelled"))
    assert not booking_status.is_cancelled_in_store(make_order())
    assert not booking_status.is_cancelled_in_store(make_order(row_type="refund", status="cancelled"))

  async def test_voidable_while_cancelled_unrefunded_and_open(self) -> None:
    cancelled = {"status": "cancelled"}
    assert booking_status.is_voidable(make_order(**cancelled))
    assert booking_status.is_voidable(make_order(**cancelled, is_paid=False))
    for closed in ({"refunded_total": Decimal(100)}, {"journal_entry_id": "je-1"}, {"invoice_id": "inv-1"}, {"manually_booked_at": MARKED}):
      assert not booking_status.is_voidable(make_order(**cancelled, **closed))
    assert not booking_status.is_voidable(make_order())

  async def test_a_void_is_outdated_once_the_store_reopens_or_refunds(self) -> None:
    voided = {"manually_booked_at": MARKED, "manually_voided": True}
    assert not booking_status.is_void_outdated(make_order(status="cancelled", **voided))
    assert booking_status.is_void_outdated(make_order(**voided))
    assert booking_status.is_void_outdated(make_order(status="cancelled", refunded_total=Decimal(100), **voided))
    assert not booking_status.is_void_outdated(make_order(manually_booked_at=MARKED))
    assert not booking_status.is_void_outdated(make_order())

  async def test_only_a_plain_storno_releases(self) -> None:
    assert booking_status.is_webshop_booking_released({"status": "reversed"}, False)
    assert not booking_status.is_webshop_booking_released({"status": "reversed"}, True)
    assert not booking_status.is_webshop_booking_released(None, False)
    for status in ("posted", "draft", "cancelled"):
      assert not booking_status.is_webshop_booking_released({"status": status}, False)

  @pytest.mark.parametrize(
    ("order", "expected"),
    [
      ({"journal_entry_id": "je-1", "status": "cancelled"}, "booked"),
      ({"manually_booked_at": MARKED}, "marked_booked"),
      ({"status": "cancelled", "manually_booked_at": MARKED, "manually_voided": True}, "voided"),
      ({"invoice_id": "inv-1", "status": "cancelled"}, "invoiced"),
      ({"legacy_transaction_id": "txn-1"}, "in_transactions"),
      ({"status": "cancelled"}, "cancelled"),
      ({"status": "cancelled", "is_paid": False}, "cancelled"),
      ({"status": "pending", "is_paid": False}, "unpaid"),
      ({}, "to_book"),
      ({"row_type": "refund", "status": "refund", "is_paid": False}, "to_book"),
      ({"journal_entry_id": "je-1", "released": True}, "to_book"),
      ({"journal_entry_id": "je-1", "legacy_transaction_id": "tx-1", "released": True}, "in_transactions"),
      ({"journal_entry_id": "je-1", "status": "cancelled", "released": True}, "cancelled"),
    ],
  )
  async def test_the_status_chip(self, order: dict[str, Any], expected: str) -> None:
    assert status_of(**order) == expected

  async def test_the_lists_booked_and_unbooked_split(self, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_period(session, company, user.id)
    standing, released = [(await insert_entry(session, company, user.id, period, LINES))[0] for _ in range(2)]
    marked = {"manually_booked_at": date(2026, 8, 2)}
    rows = {
      "open": await insert_order(session, company, user),
      "booked": await insert_order(session, company, user, journal_entry_id=standing),
      "released": await insert_order(session, company, user, journal_entry_id=released),
      "marked": await insert_order(session, company, user, **marked),
      "voided": await insert_order(session, company, user, **marked, manually_voided=True),
    }

    async def listed(booked: Any, ids: list[str]) -> set[str]:
      condition, params = booking_status.where_webshop_order_booked(booked, ids)
      found = set((await session.execute(text(f"SELECT id FROM webshop_orders WHERE company_id = :c AND {condition}"), {"c": company, **params})).scalars())
      return {name for name, order_id in rows.items() if order_id in found}

    assert await listed("unbooked", []) == {"open"}
    assert await listed("booked", []) == {"booked", "released", "marked"}
    assert await listed("unbooked", [str(released)]) == {"open", "released"}
    assert await listed("booked", [str(released)]) == {"booked", "marked"}


class TestReleasedBookings:
  async def entry(self, session: AsyncSession, company: UUID, user: User, period: UUID, status: str = "reversed", **columns: Any) -> UUID:
    """An entry in a state the engine reaches by several verifikat: set past the immutability trigger, which is not the
    subject."""
    corrects = columns.pop("correction_of_id", None)
    entry, _ = await insert_entry(session, company, user.id, period, LINES, voucher_series="L", source_type=columns.pop("source_type", "webshop_order"))
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(
      text("UPDATE journal_entries SET status = :s, correction_of_id = :corrects WHERE id = :id"), {"s": status, "corrects": corrects, "id": entry}
    )
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    return entry

  async def test_returns_the_verifikat_a_plain_storno_reversed(self, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_period(session, company, user.id)
    released = await self.entry(session, company, user, period)
    posted = await self.entry(session, company, user, period, "posted")
    fixed = await self.entry(session, company, user, period)
    await self.entry(session, company, user, period, "posted", correction_of_id=fixed)
    # A rättelse abandoned before it posted replaces nothing.
    await self.entry(session, company, user, period, "cancelled", correction_of_id=released)
    other = await insert_company(session, user.id, name="Andra AB")
    elsewhere = await self.entry(session, other, user, await insert_period(session, other, user.id))

    found = await read_released_webshop_bookings(session, company, [released, posted, fixed, elsewhere, None, str(released)])
    assert [(b.id, b.voucher_series, b.fiscal_period_id) for b in found.values()] == [(str(released), "L", str(period))]

  async def test_reads_nothing_for_orders_that_name_no_verifikat(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "journal_entries")
    assert await read_released_webshop_bookings(session, company, [None, None]) == {}

  async def test_the_companys_released_verifikat_an_order_still_names(self, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_period(session, company, user.id)
    waiting, rebooked, fixed = [await self.entry(session, company, user, period) for _ in range(3)]
    await self.entry(session, company, user, period, "posted", correction_of_id=fixed)
    posted = await self.entry(session, company, user, period, "posted")
    manual = await self.entry(session, company, user, period, source_type="manual")
    for entry in (waiting, waiting, fixed, posted, manual):
      await insert_order(session, company, user, journal_entry_id=entry)
    # Booked again: no order names it.
    assert rebooked is not None
    assert list(await read_company_released_webshop_bookings(session, company)) == [str(waiting)]

  async def test_raises_when_a_read_fails(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "journal_entries")
    with pytest.raises(DatabaseError, match="webshop order booking"):
      await read_company_released_webshop_bookings(session, company)
    with pytest.raises(DatabaseError, match="webshop order booking"):
      await read_released_webshop_bookings(session, company, [uuid4()])


class TestEnsureAccounts:
  async def chart(self, session: AsyncSession, company: UUID) -> dict[str, Any]:
    rows = await session.execute(text("SELECT * FROM chart_of_accounts WHERE company_id = :c"), {"c": company})
    return {r.account_number: r for r in rows}

  @pytest_asyncio.fixture(autouse=True)
  async def _empty_chart(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": company})

  async def test_creates_the_prefill_accounts_a_seeded_chart_is_missing(self, session: AsyncSession, company: UUID, user: User) -> None:
    await ensure_webshop_prefill_accounts(session, company, user.id, ["1686", "3740", "3740"], LOG)
    chart = await self.chart(session, company)
    assert set(chart) == {"1686", "3740"}
    clearing = chart["1686"]
    assert (clearing.account_name, clearing.account_class, clearing.account_type, clearing.normal_balance) == (
      "Fordringar för kontokort och kuponger",
      1,
      "asset",
      "debit",
    )
    assert (clearing.user_id, clearing.is_active, clearing.is_system_account, clearing.plan_type) == (user.id, True, False, "full_bas")

  async def test_never_creates_an_account_outside_the_closed_set(self, session: AsyncSession, company: UUID, user: User) -> None:
    # 1930 and 4010 are accounts a user may have picked, 9999 a typo, 3106 the country presets'. None are ours to create.
    await ensure_webshop_prefill_accounts(session, company, user.id, ["1930", "4010", "9999", "3106"], LOG)
    assert await self.chart(session, company) == {}

  async def test_reactivates_instead_of_duplicating_and_leaves_an_active_account(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "3740", is_active=False)
    await insert_account(session, company, user.id, "3001", account_name="Egen text")
    await ensure_webshop_prefill_accounts(session, company, user.id, ["3740", "3001"], LOG)
    chart = await self.chart(session, company)
    assert {number: r.is_active for number, r in chart.items()} == {"3740": True, "3001": True}
    assert chart["3001"].account_name == "Egen text"

  async def test_an_empty_line_set_reads_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    await rename_table(session, "chart_of_accounts")
    logged: list[Any] = []

    class Log:
      def warning(self, *args: Any, **_kwargs: Any) -> None:
        logged.append(args)

    await ensure_webshop_prefill_accounts(session, company, user.id, [], Log())  # type: ignore[arg-type]
    assert logged == []
    # A lookup failure is swallowed and logged, so booking still reaches the engine.
    await ensure_webshop_prefill_accounts(session, company, user.id, ["1686"], Log())  # type: ignore[arg-type]
    assert len(logged) == 1

  async def test_swallows_an_insert_failure(self, session: AsyncSession, company: UUID, user: User) -> None:
    await refuse(session, "chart_of_accounts", "BEFORE INSERT")
    await ensure_webshop_prefill_accounts(session, company, user.id, ["1686"], LOG)
    assert await scalar(session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c", c=company) == 0

  async def test_the_country_presets_accounts_with_vat_code_oss_on_3106(self, session: AsyncSession, company: UUID, user: User) -> None:
    await ensure_country_preset_accounts(session, company, user.id, ["3106", "2670", "3105", "3305", "3308", "1686"], LOG)
    chart = await self.chart(session, company)
    assert {number: r.default_vat_treatment for number, r in chart.items()} == {"3106": "oss", "2670": None, "3105": None, "3305": None, "3308": None}


class TestBookingFacts:
  async def test_the_sale_is_booked_on_the_day_it_was_paid(self) -> None:
    assert default_entry_date(make_order(paid_date="2026-08-03")) == "2026-08-03"
    assert default_entry_date(make_order(paid_date=None, order_date=date(2026, 8, 1))) == "2026-08-01"

  @pytest.mark.parametrize(
    ("total", "tax", "expected"),
    [
      (125, 25, (25, 100, 25)),
      ("-112", "-12", (12, 100, 12)),
      ("106.01", "6", (6, "100.01", 6)),
      (100, 0, (0, 100, 0)),
      (10, 10, (0, 10, 0)),
      (119, 19, (25, 100, 19)),
    ],
  )
  async def test_the_fallback_breakdown_infers_one_bucket(self, total: Any, tax: Any, expected: tuple[Any, ...]) -> None:
    [bucket] = fallback_vat_breakdown(Decimal(total), Decimal(tax))
    assert (bucket["rate"], bucket["net"], bucket["tax"]) == tuple(Decimal(e) for e in expected)

  async def test_the_business_event_of_an_order_and_a_refund(self, session: AsyncSession, company: UUID, user: User) -> None:
    order_id = await insert_order(session, company, user, currency="EUR", total_sek=Decimal("5615.00"), exchange_rate=Decimal("11.23"))
    order = await load_webshop_order(session, company, str(order_id))
    assert order is not None
    basis: Any = {"link_basis": "user_created", "link_evidence": {"pending_operation_id": "op-1"}}
    event = webshop_order_business_event(order, basis)
    assert event == {
      "kind": "sale.webshop_order",
      "category": "income.sales",
      "occurredOn": "2026-08-01",
      "currency": "EUR",
      "amount": 500,
      "amountSek": 5615,
      "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": 1123}],
      "evidence": {"direction": "in", "link_basis": "user_created", "link_evidence": {"pending_operation_id": "op-1"}},
      "pendingOperationId": "op-1",
      "mappingVersion": event["mappingVersion"],
      "jurisdiction": "SE",
    }
    assert event["mappingVersion"].startswith("se.webshop-order-lines")
    refund = webshop_order_business_event({**order, "row_type": "refund", "total": Decimal(-500), "total_tax": Decimal(0)}, basis | {"link_evidence": None})
    assert (refund["amount"], refund["taxAmounts"], refund["evidence"]) == (500, [], {"direction": "out", "link_basis": "user_created"})


class TestLoad:
  async def test_another_companys_order_does_not_exist(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await insert_company(session, user.id, name="Andra AB")
    order = await insert_order(session, other, user)
    assert await load_webshop_order(session, company, str(order)) is None
    assert (await row(session, "webshop_orders", order))["company_id"] == other
