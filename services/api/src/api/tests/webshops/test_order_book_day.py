"""Ports of src/lib/webshop-orders/__tests__/book-day.test.ts (24) and day-underlag.test.ts (3).

The TS faked the tables and the engine; here a day is booked for real and read back. A lost race is a competing write between the
draft and the claim."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pypdfium2
import pytest
import pytest_asyncio
from api.bookkeeping import document_service, engine, posting_port, storno_service
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.service import AccountsNotInChartError, FiscalPeriodNotFoundError
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import insert_account, insert_period
from api.tests.salary.conftest import refuse, rename_table
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import book_day, day_underlag
from api.webshop_orders.book_day import book_webshop_day, day_lines_sha256, sum_day_lines, webshop_day_business_event
from api.webshop_orders.day_underlag import DayUnderlagModel, build_day_underlag_model, day_underlag_filename, render_webshop_day_underlag_pdf
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DAY = date(2026, 10, 14)
STORE = "butik.myshopify.com"
INPUT = {"platform": "shopify", "store_scope": STORE, "date": DAY.isoformat(), "payment_method": "shopify_payments"}
ORDER: dict[str, Any] = {
  "platform": "shopify",
  "store_scope": STORE,
  "status": "paid",
  "order_date": DAY,
  "paid_date": DAY,
  "total": Decimal(125),
  "total_tax": Decimal(25),
  "total_sek": Decimal(125),
  "vat_breakdown": [{"rate": 25, "net": 100, "tax": 25}],
  "customer_country": "SE",
  "payment_method": "shopify_payments",
}
DOUBLED = {"total": Decimal(250), "total_tax": Decimal(50), "total_sek": Decimal(250), "vat_breakdown": [{"rate": 25, "net": 200, "tax": 50}]}
OTHER_PLACE = "WEBSHOP_ORDER_REBOOK_OTHER_SERIES_OR_YEAR"


def line(account: str, debit: str | int = 0, credit: str | int = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit)}


class Store:
  """The test user's company with an open 2026 and the accounts of a card sale, and one Shopify store."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session, self.company, self.user, self.period = session, company, user, period
    self.count = 0

  async def order(self, **columns: Any) -> UUID:
    self.count += 1
    created_at = datetime(2026, 10, 14, 10, tzinfo=UTC) + timedelta(minutes=self.count)
    return await insert_order(self.session, self.company, self.user, **{**ORDER, "order_number": f"#10{self.count}", "created_at": created_at, **columns})

  async def refund(self, parent: UUID, **columns: Any) -> UUID:
    amounts = {"total": Decimal(-50), "total_tax": Decimal(-10), "total_sek": Decimal(-50), "vat_breakdown": [{"rate": 25, "net": 40, "tax": 10}]}
    return await self.order(**{"row_type": "refund", "parent_order_id": parent, "status": "refund", **amounts, **columns})

  async def book(self, *, dry_run: bool = False, **input_: Any) -> dict[str, Any]:
    return await book_webshop_day(self.session, self.company, self.user.id, {**INPUT, **input_}, dry_run=dry_run)

  async def change(self, order: UUID, **columns: Any) -> None:
    values = {key: json.dumps(value) if key == "vat_breakdown" else value for key, value in columns.items()}
    await self.session.execute(text(f"UPDATE webshop_orders SET {', '.join(f'{c} = :{c}' for c in values)} WHERE id = :id"), values | {"id": order})

  async def entry(self, *, period: UUID | None = None, series: str = "L", entry_date: date = DAY) -> UUID:
    """A posted verifikat, numbered by the engine: a storno takes the next number of its series."""
    input_ = {
      "fiscal_period_id": str(period or self.period),
      "entry_date": entry_date.isoformat(),
      "description": "Dagsförsäljning",
      "source_type": "webshop_order",
      "voucher_series": series,
      "lines": [line("1686", 125), line("3001", credit=125)],
    }
    return UUID(str((await engine.create_journal_entry(self.session, str(self.company), str(self.user.id), input_))["id"]))

  async def reversed_entry(self, **columns: Any) -> UUID:
    """A verifikat of the orders naming it, reversed by a plain storno."""
    entry = await self.entry(**columns)
    await engine.reverse_entry(self.session, self.company, self.user.id, str(entry))
    return entry

  async def booked_by(self, order: UUID) -> UUID | None:
    return (await row(self.session, "webshop_orders", order))["journal_entry_id"]

  async def entries(self) -> list[str]:
    statement = text("SELECT status FROM journal_entries WHERE company_id = :c ORDER BY status")
    return list((await self.session.execute(statement, {"c": self.company})).scalars())


@pytest_asyncio.fixture
async def store(session: AsyncSession, company: UUID, user: User) -> Store:
  period = await insert_period(session, company, user.id)
  for account in ("1686", "2611", "3001"):
    await insert_account(session, company, user.id, account)
  return Store(session, company, user, period)


def after_draft(monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[Any]]) -> None:
  """`act` lands between the draft and the claim: a sync or another request got there first."""
  draft = posting_port.draft_journal_entry

  async def drafted(*args: Any, **kwargs: Any) -> Any:
    entry = await draft(*args, **kwargs)
    await act()
    return entry

  monkeypatch.setattr(posting_port, "draft_journal_entry", drafted)


def failing_commit(monkeypatch: pytest.MonkeyPatch) -> None:
  async def commit(*_: Any, **__: Any) -> Any:
    raise RuntimeError("commit failed")

  monkeypatch.setattr(posting_port, "commit_journal_entry", commit)


def refused(outcome: dict[str, Any]) -> tuple[str, dict[str, Any]]:
  assert outcome["ok"] is False
  return outcome["code"], outcome.get("details") or {}


def booked(outcome: dict[str, Any]) -> tuple[UUID, list[UUID]]:
  """The verifikat and the orders on it."""
  assert outcome["ok"] is True, outcome
  data = outcome["data"]
  return UUID(data["journal_entry_id"]), [UUID(order["webshop_order_id"]) for order in data["booked"]]


def skips(outcome: dict[str, Any]) -> list[tuple[UUID, str]]:
  return [(UUID(order["webshop_order_id"]), order["code"]) for order in outcome["data"]["skipped"]]


def sides(lines: list[Any]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestSumDayLines:
  def test_sums_every_order_per_account_and_side_debits_first(self) -> None:
    sale = [line("1686", 125), line("3001", credit=100), line("2611", credit=25)]
    small = [line("1686", "0.3"), line("3001", credit="0.1"), line("2611", credit="0.2")]
    # A refund: the reverse sides, kept apart from the sales.
    refund = [line("3001", 40), line("2611", 10), line("1686", credit=50)]
    lines = sum_day_lines([sale, small, refund], "Dag")
    assert sides(lines) == [
      ("1686", Decimal("125.3"), 0),
      ("2611", 10, 0),
      ("3001", 40, 0),
      ("1686", 0, 50),
      ("2611", 0, Decimal("25.2")),
      ("3001", 0, Decimal("100.1")),
    ]
    assert engine.validate_balance(lines)[0]
    assert {ln["line_description"] for ln in lines} == {"Dag"}

  def test_the_fingerprint_follows_the_amounts_not_their_scale(self) -> None:
    assert day_lines_sha256([line("1686", "125.00")]) == day_lines_sha256([line("1686", 125)])
    assert day_lines_sha256([line("1686", "125.01")]) != day_lines_sha256([line("1686", 125)])


class TestBusinessEvent:
  @pytest.mark.parametrize(("gross", "direction"), [(325, "in"), (-50, "out")])
  def test_names_the_day_and_which_way_the_money_moved(self, gross: int, direction: str) -> None:
    event = webshop_day_business_event("2026-10-14", Decimal(gross), Decimal(gross) / 5, link_basis_columns("user_created"))
    assert (event["kind"], event["occurredOn"], event["amount"], event["amountSek"]) == ("sale.webshop_order", "2026-10-14", abs(gross), abs(gross))
    assert event["taxAmounts"] == [{"tax": "vat", "treatment": None, "amount_sek": abs(gross) / 5}]
    assert event["evidence"]["direction"] == direction

  def test_a_day_without_vat_names_no_tax(self) -> None:
    assert webshop_day_business_event("2026-10-14", Decimal(10), Decimal(0), link_basis_columns("user_created"))["taxAmounts"] == []


@pytest.mark.asyncio
class TestBookWebshopDay:
  async def test_books_the_day_as_one_verifikat_links_every_row_and_archives_the_summary(self, store: Store) -> None:
    await upsert_settings(store.session, store.company, store.user.id, company_name="Exempel AB", org_number="556677-8899")
    a, b = await store.order(), await store.order(**DOUBLED)
    refund = await store.refund(a)
    other_method = await store.order(payment_method="paypal")
    other_day = await store.order(paid_date=date(2026, 10, 15), order_date=date(2026, 10, 15))
    standing = await store.entry()
    already = await store.order(journal_entry_id=standing)

    outcome = await store.book()
    entry_id, orders = booked(outcome)
    assert orders == [a, b, refund]
    assert [order["total_sek"] for order in outcome["data"]["booked"]] == [125, 250, -50]
    assert (outcome["created"], outcome["data"]["entry_date"], outcome["data"]["skipped"], "warnings" in outcome) == (True, "2026-10-14", [], False)

    entry = await row(store.session, "journal_entries", entry_id)
    assert (entry["status"], entry["source_type"], entry["source_id"], entry["entry_date"]) == ("posted", "webshop_order", None, DAY)
    assert (entry["voucher_series"], entry["voucher_number"]) == (outcome["data"]["voucher_series"], outcome["data"]["voucher_number"])
    assert entry["description"] == "Dagsförsäljning 2026-10-14 Butiken (shopify_payments)"
    assert entry["notes"] == "2 ordrar och 1 återbetalningar. Underlag: dagssammanställning med varje order."
    stored = await store.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"), {"e": entry_id}
    )
    assert [tuple(ln) for ln in stored] == [("1686", 375, 0), ("2611", 10, 0), ("3001", 40, 0), ("1686", 0, 50), ("2611", 0, 75), ("3001", 0, 300)]

    assert [await store.booked_by(order) for order in (a, b, refund)] == [entry_id] * 3
    assert [await store.booked_by(order) for order in (other_method, other_day, already)] == [None, None, standing]

    document = await row(store.session, "document_attachments", UUID(outcome["data"]["underlag_document_id"]))
    assert document["file_name"] == "Dagssammanstallning_Shopify_2026-10-14_shopify_payments.pdf"
    assert (document["upload_source"], document["journal_entry_id"]) == ("system", entry_id)
    stored_file = await document_service.download_documents_bucket_object(document["storage_path"])
    printed = pypdfium2.PdfDocument(stored_file.data)[0].get_textpage().get_text_range()
    for wanted in (f"Verifikat {entry['voucher_series']}{entry['voucher_number']}", "Exempel AB", "2 ordrar, 1 återbetalningar", "#101", "#103"):
      assert wanted in printed

  async def test_previews_on_a_dry_run_and_writes_nothing(self, store: Store) -> None:
    order = await store.order()
    outcome = await store.book(dry_run=True)
    preview = outcome["preview"]
    assert (outcome["ok"], outcome["dryRun"], preview["order_ids"], preview["warnings"]) == (True, True, [str(order)], [])
    assert (preview["date"], preview["store_label"], preview["platform"], preview["store_scope"]) == ("2026-10-14", "Butiken", "shopify", STORE)
    assert (preview["journal_entry"]["total_debit"], preview["journal_entry"]["total_credit"]) == (125, 125)
    assert await store.entries() == []
    assert await store.booked_by(order) is None

  async def test_takes_a_row_without_a_paid_date_on_its_order_date(self, store: Store) -> None:
    order = await store.order(paid_date=None)
    paid_later = await store.order(paid_date=date(2026, 10, 15))
    entry, orders = booked(await store.book())
    assert (orders, await store.booked_by(order), await store.booked_by(paid_later)) == ([order], entry, None)

  async def test_leaves_out_an_order_that_needs_review_and_books_the_rest(self, store: Store) -> None:
    order, no_split = await store.order(), await store.order(vat_breakdown=[])
    outcome = await store.book()
    entry, orders = booked(outcome)
    assert (orders, skips(outcome)) == ([order], [(no_split, "WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING")])
    assert outcome["data"]["skipped"][0]["message_sv"] != "WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING"
    (warning,) = outcome["warnings"]
    assert (warning["code"], warning["message_sv"]) == (
      "WEBSHOP_DAY_ORDERS_SKIPPED",
      "1 ordrar ingår inte och ligger kvar under Att bokföra. Bokför dem en och en.",
    )
    assert (await store.booked_by(order), await store.booked_by(no_split)) == (entry, None)

  async def test_refuses_when_no_order_of_the_day_can_be_booked_unattended(self, store: Store) -> None:
    await store.order(vat_breakdown=[])
    code, details = refused(await store.book())
    assert (code, [order["code"] for order in details["skipped"]]) == ("WEBSHOP_DAY_NOTHING_BOOKABLE", ["WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING"])
    assert await store.entries() == []

  async def test_refuses_an_empty_day(self, store: Store) -> None:
    await store.order(payment_method="paypal")
    assert refused(await store.book()) == ("WEBSHOP_DAY_EMPTY", {"date": "2026-10-14", "payment_method": "shopify_payments"})

  async def test_never_books_another_companys_orders(self, store: Store) -> None:
    await store.order()
    outcome = await book_webshop_day(store.session, uuid4(), store.user.id, INPUT)
    assert refused(outcome)[0] == "WEBSHOP_DAY_EMPTY"

  async def test_refuses_a_day_of_more_rows_than_one_booking_takes(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(book_day, "MAX_DAY_ROWS", 1)
    first = await store.order()
    await store.order()
    assert refused(await store.book()) == ("WEBSHOP_DAY_TOO_MANY_ROWS", {"max": 1})
    assert booked(await store.book(expected_order_ids=[str(first)]))[1] == [first]

  async def test_refuses_when_a_reviewed_row_was_booked_since(self, store: Store) -> None:
    a, b = await store.order(), await store.order()
    await store.change(b, journal_entry_id=await store.entry())
    assert refused(await store.book(expected_order_ids=[str(a), str(b)])) == ("WEBSHOP_DAY_CHANGED", {"webshop_order_ids": [str(b)]})
    assert await store.entries() == ["posted"]
    assert await store.booked_by(a) is None
    assert refused(await store.book(expected_order_ids=[str(b)]))[0] == "WEBSHOP_DAY_CHANGED"

  async def test_books_only_the_reviewed_rows_when_an_order_arrives_after_the_review(self, store: Store) -> None:
    order, late = await store.order(), await store.order()
    entry, orders = booked(await store.book(expected_order_ids=[str(order)]))
    assert (orders, await store.booked_by(order), await store.booked_by(late)) == ([order], entry, None)

  async def test_an_approval_books_the_reviewed_lines_and_no_others(self, store: Store) -> None:
    order = await store.order()
    sha = (await store.book(dry_run=True))["preview"]["lines_sha256"]
    approval = {"expected_order_ids": [str(order)], "expected_lines_sha256": sha}
    # The store raises the order after the review.
    await store.change(order, **DOUBLED)
    code, details = refused(await store.book(**approval))
    assert (code, details.keys()) == ("WEBSHOP_DAY_CHANGED", {"lines_sha256"})
    assert details["lines_sha256"] != sha
    assert await store.entries() == []
    await store.change(order, **{key: ORDER[key] for key in DOUBLED})
    assert booked(await store.book(**approval))[1] == [order]

  @pytest.mark.parametrize("columns", [{"total": Decimal(999), "total_sek": Decimal(999)}, {"status": "cancelled", "refunded_total": 0}])
  async def test_loses_the_day_to_a_row_changed_between_its_derivation_and_the_claim(
    self, store: Store, monkeypatch: pytest.MonkeyPatch, columns: dict[str, Any]
  ) -> None:
    a, b = await store.order(), await store.order()
    after_draft(monkeypatch, lambda: store.change(b, **columns))
    assert refused(await store.book()) == ("WEBSHOP_DAY_CHANGED", {"webshop_order_ids": [str(b)]})
    assert [await store.booked_by(order) for order in (a, b)] == [None, None]
    assert await store.entries() == ["cancelled"]

  async def test_keeps_the_day_when_a_status_moves_on_without_a_cancel(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await store.order()
    after_draft(monkeypatch, lambda: store.change(order, status="completed"))
    assert booked(await store.book())[1] == [order]

  async def test_loses_the_whole_day_to_a_row_booked_between_the_read_and_the_claim(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, race = await store.order(), await store.order(), await store.entry()
    after_draft(monkeypatch, lambda: store.change(b, journal_entry_id=race))
    assert refused(await store.book()) == ("WEBSHOP_DAY_CHANGED", {"claimed": 1, "expected": 2})
    assert [await store.booked_by(order) for order in (a, b)] == [None, race]
    assert await store.entries() == ["cancelled", "posted"]

  async def test_cancels_the_draft_when_the_database_refuses_the_claim(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await store.order()
    after_draft(monkeypatch, lambda: refuse(store.session, "webshop_orders", "BEFORE UPDATE"))
    assert refused(await store.book()) == ("WEBSHOP_DAY_BOOKING_FAILED", {})
    assert (await store.booked_by(order), await store.entries()) == (None, ["cancelled"])

  async def test_releases_the_claims_and_cancels_the_draft_when_the_commit_fails(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await store.order()
    failing_commit(monkeypatch)
    assert refused(await store.book()) == ("WEBSHOP_DAY_BOOKING_FAILED", {})
    assert (await store.booked_by(order), await store.entries()) == (None, ["cancelled"])

  async def test_finishes_the_booking_when_the_commit_posted_but_its_answer_was_lost(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    commit = posting_port.commit_journal_entry

    async def lost(*args: Any, **kwargs: Any) -> Any:
      await commit(*args, **kwargs)
      raise RuntimeError("fetch failed")

    monkeypatch.setattr(posting_port, "commit_journal_entry", lost)
    order = await store.order()
    outcome = await store.book()
    entry = await row(store.session, "journal_entries", booked(outcome)[0])
    assert (entry["status"], outcome["data"]["voucher_number"], await store.booked_by(order)) == ("posted", entry["voucher_number"], entry["id"])

  async def test_refuses_a_locked_day_before_drafting(self, store: Store) -> None:
    await store.order()
    await upsert_settings(store.session, store.company, store.user.id, bookkeeping_locked_through=DAY)
    code, details = refused(await store.book())
    assert (code, details["reason"], details["entry_date"]) == ("PERIOD_LOCKED", "company_lock_date_covers", "2026-10-14")
    assert await store.entries() == []

  async def test_refuses_a_day_no_fiscal_year_covers(self, store: Store) -> None:
    await store.order(paid_date=date(2025, 12, 31))
    outcome = await store.book(date="2025-12-31")
    assert refused(outcome) == (FiscalPeriodNotFoundError().code, {})
    assert isinstance(outcome["error"], FiscalPeriodNotFoundError)

  async def test_refuses_the_stores_own_account_missing_from_the_chart(self, store: Store) -> None:
    await insert(
      store.session,
      "webshop_store_settings",
      company_id=store.company,
      user_id=store.user.id,
      platform="shopify",
      store_scope=STORE,
      payment_method_account_map=json.dumps({"shopify_payments": {"mode": "book", "account": "1999"}}),
    )
    await store.order()
    outcome = await store.book()
    assert isinstance(outcome["error"], AccountsNotInChartError)
    assert outcome["error"].accountNumbers == ["1999"]
    assert await store.entries() == []

  async def test_a_failed_settings_read_books_nothing(self, store: Store) -> None:
    await store.order()
    await rename_table(store.session, "webshop_store_settings")
    assert refused(await store.book()) == ("WEBSHOP_ORDER_READ_FAILED", {})
    assert await store.entries() == []

  async def test_still_books_when_the_summary_cannot_be_archived(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> Any:
      raise RuntimeError("render failed")

    monkeypatch.setattr(day_underlag, "render_webshop_day_underlag_pdf", down)
    order = await store.order()
    outcome = await store.book()
    assert (booked(outcome)[1], outcome["data"]["underlag_document_id"]) == ([order], None)
    assert [warning["code"] for warning in outcome["warnings"]] == ["WEBSHOP_DAY_UNDERLAG_NOT_ARCHIVED"]


@pytest.mark.asyncio
class TestReleasedOrders:
  """Orders a plain storno released from their verifikat, in series L of the day's fiscal year."""

  async def test_books_them_in_the_reversed_verifikats_series_moving_each_pointer(self, store: Store) -> None:
    released = await store.reversed_entry()
    orders = [await store.order(), await store.order(journal_entry_id=released), await store.order(journal_entry_id=released)]
    outcome = await store.book()
    entry_id, on_it = booked(outcome)
    assert (on_it, outcome["data"]["skipped"]) == (orders, [])
    entry = await row(store.session, "journal_entries", entry_id)
    assert (entry["voucher_series"], entry["fiscal_period_id"]) == ("L", store.period)
    assert [await store.booked_by(order) for order in orders] == [entry_id] * 3

  async def test_leaves_out_a_row_released_in_another_fiscal_year(self, store: Store) -> None:
    last_year = await insert_period(store.session, store.company, store.user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    released = await store.reversed_entry(period=last_year, entry_date=date(2025, 10, 14))
    fresh, elsewhere = await store.order(), await store.order(journal_entry_id=released)
    outcome = await store.book()
    entry_id, orders = booked(outcome)
    assert (orders, skips(outcome)) == ([fresh], [(elsewhere, OTHER_PLACE)])
    assert outcome["data"]["skipped"][0]["details"] == {"journal_entry_id": str(released), "voucher_series": "L", "fiscal_period_id": str(last_year)}
    assert (await row(store.session, "journal_entries", entry_id))["voucher_series"] != "L"
    assert await store.booked_by(elsewhere) == released

  async def test_leaves_out_a_released_row_of_another_series_than_the_first(self, store: Store) -> None:
    released, released_in_b = await store.reversed_entry(), await store.reversed_entry(series="B")
    first, other_series = await store.order(journal_entry_id=released), await store.order(journal_entry_id=released_in_b)
    outcome = await store.book()
    entry_id, orders = booked(outcome)
    assert (orders, skips(outcome)) == ([first], [(other_series, OTHER_PLACE)])
    assert (await row(store.session, "journal_entries", entry_id))["voucher_series"] == "L"
    assert await store.booked_by(other_series) == released_in_b

  async def test_gives_a_released_row_its_reversed_verifikat_back_when_the_commit_fails(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    released = await store.reversed_entry()
    fresh, rebooked = await store.order(), await store.order(journal_entry_id=released)
    failing_commit(monkeypatch)
    assert refused(await store.book()) == ("WEBSHOP_DAY_BOOKING_FAILED", {})
    assert [await store.booked_by(order) for order in (fresh, rebooked)] == [None, released]
    assert (await store.entries()).count("cancelled") == 1

  async def test_leaves_a_row_out_while_a_rattelse_stands_in_place_of_its_verifikat(self, store: Store) -> None:
    entry = await store.entry()
    lines = [{"account_number": "1686", "debit_amount": 100, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 100}]
    await storno_service.correct_entry(store.session, store.company, store.user.id, str(entry), lines)
    fresh, corrected = await store.order(), await store.order(journal_entry_id=entry)
    assert booked(await store.book())[1] == [fresh]
    assert await store.booked_by(corrected) == entry

  async def test_leaves_a_row_out_whose_verifikat_is_posted_again(self, store: Store) -> None:
    entry = await store.entry()
    fresh, posted_again = await store.order(), await store.order(journal_entry_id=entry)
    assert booked(await store.book())[1] == [fresh]
    assert await store.booked_by(posted_again) == entry


def day_model() -> DayUnderlagModel:
  base = {
    "row_type": "order",
    "order_date": "2026-10-14",
    "paid_date": "2026-10-14",
    "customer_country": "se",
    "currency": "SEK",
    "total_sek": None,
    "exchange_rate": None,
  }
  euro = {"customer_country": "DE", "currency": "EUR", "total": Decimal(10), "total_tax": Decimal(2), "total_sek": Decimal("115.5")}
  return build_day_underlag_model(
    platform="shopify",
    store_label="Butiken",
    date="2026-10-14",
    payment_method="paypal",
    orders=[
      {**base, "order_number": "#1001", "total": Decimal(125), "total_tax": Decimal(25)},
      # A euro order books in SEK at its own rate.
      {**base, **euro, "order_number": "#1002", "exchange_rate": Decimal("11.55")},
      {**base, "order_number": "#1001", "row_type": "refund", "paid_date": None, "total": Decimal(-50), "total_tax": Decimal(-10)},
    ],
    lines=[line("1686", "240.5"), line("1686", credit=50), line("3001", credit="152.4"), line("2611", credit="38.1")],
    voucher_label="L41",
  )


class TestDayUnderlag:
  def test_lists_every_order_with_its_sek_amount_and_vat_and_sums_the_day(self) -> None:
    model = day_model()
    assert [(r.order_number, r.kind, r.paid_date, r.country, r.total_sek, r.vat_sek) for r in model.rows] == [
      ("#1001", "Order", "2026-10-14", "SE", 125, 25),
      ("#1002", "Order", "2026-10-14", "DE", Decimal("115.5"), Decimal("23.1")),
      ("#1001", "Återbetalning", "2026-10-14", "SE", -50, -10),
    ]
    assert (model.order_count, model.refund_count, model.platform_label) == (2, 1, "Shopify")
    assert (model.total_sek, model.vat_sek) == (Decimal("190.5"), Decimal("38.1"))
    assert (model.total_debit, model.total_credit) == (Decimal("240.5"), Decimal("240.5"))

  @pytest.mark.asyncio
  async def test_renders_a_pdf_named_after_the_platform_day_and_payment_method(self) -> None:
    model = day_model()
    rendered = await render_webshop_day_underlag_pdf(model, {"company_name": "Exempel AB", "org_number": "556677-8899"}, "2026-10-15")
    assert rendered.filename == day_underlag_filename(model) == "Dagssammanstallning_Shopify_2026-10-14_paypal.pdf"
    printed = pypdfium2.PdfDocument(rendered.bytes)[0].get_textpage().get_text_range().replace("\xa0", " ")
    for wanted in ("Butiken (Shopify) · 2026-10-14", "Verifikat L41", "10,00 EUR", "115,50", "23,10", "240,50", "Org.nr: 556677-8899", "Sida 1 av 1"):
      assert wanted in printed
