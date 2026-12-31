"""Port of src/lib/webshop-orders/__tests__/service-released.test.ts (6): the machine doors' service on an order a plain storno
released from its verifikat. The TS ran the list and the read through lib/operations/webshop-orders.ts, whose booking_status is
webshop_order_booking_status of what the service answers: read_status is that line.

The rest covers what Accounted's operation tests (agent.api.23) reach through the doors: the filters, the prefill, every refusal of
the dry run, and a real booking with its bank row. The advisories are pinned by test_parity_webshops_service.py."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine, posting_port
from api.currency import riksbanken
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction
from api.tests.ledger.conftest import insert_account, insert_period
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import order_underlag, service
from api.webshop_orders.booking_status import webshop_order_booking_status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def line(account: str, debit: str | int = 0, credit: str | int = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit)}


LINES = [line("1930", 500), line("3001", credit=400), line("2611", credit=100)]


class Shop:
  """The test user's company with a 2026 period and the accounts of LINES."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session, self.company, self.user, self.period = session, company, user, period

  async def order(self, **overrides: Any) -> str:
    return str(await insert_order(self.session, self.company, self.user, **overrides))

  async def listed(self, **input_: Any) -> dict[str, Any]:
    outcome = await service.list_webshop_orders(self.session, self.company, input_)
    assert outcome["ok"]
    return outcome["data"]

  async def ids(self, **input_: Any) -> list[str]:
    return [order["id"] for order in (await self.listed(**input_))["orders"]]

  async def get(self, order_id: str) -> dict[str, Any]:
    return await service.get_webshop_order(self.session, self.company, order_id)

  async def book(self, order_id: str, *, dry_run: bool = False, **input_: Any) -> dict[str, Any]:
    given = {"webshop_order_id": order_id, "lines": LINES, **input_}
    return await service.book_webshop_order_with_lines(self.session, self.company, self.user.id, given, dry_run=dry_run)

  async def entries(self) -> int:
    return (await self.session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": self.company})).scalar_one()

  async def store_settings(self, **columns: Any) -> None:
    await insert(
      self.session, "webshop_store_settings", company_id=self.company, user_id=self.user.id, platform="woocommerce", store_scope="butik.example.se", **columns
    )


@pytest_asyncio.fixture
async def shop(session: AsyncSession, company: UUID, user: User) -> Shop:
  period = await insert_period(session, company, user.id)
  for account in ("1930", "3001", "2611"):
    await insert_account(session, company, user.id, account)
  return Shop(session, company, user, period)


@pytest_asyncio.fixture
async def booked(shop: Shop) -> dict[str, tuple[str, str | None]]:
  """Three orders by name with the verifikat each names: one a storno released, one booked, one never booked."""
  orders: dict[str, tuple[str, str | None]] = {}
  for hour, name in ((12, "released"), (11, "booked")):
    order = await shop.order(created_at=datetime(2026, 8, 1, hour, tzinfo=UTC))
    outcome = await shop.book(order, voucher_series="L")
    orders[name] = (order, outcome["data"]["journal_entry_id"])
  await engine.reverse_entry(shop.session, shop.company, shop.user.id, orders["released"][1])
  return {**orders, "fresh": (await shop.order(created_at=datetime(2026, 8, 1, 10, tzinfo=UTC)), None)}


def read_status(order: dict[str, Any], released_entry_ids: list[str]) -> str:
  return webshop_order_booking_status(order, released=order["journal_entry_id"] in released_entry_ids)


def refusal(outcome: dict[str, Any], code: str) -> Any:
  assert (outcome["ok"], outcome.get("code")) == (False, code)
  return outcome.get("details")


class TestListWebshopOrders:
  async def test_says_to_book_for_an_order_its_storno_released_and_booked_for_one_whose_verifikat_stands(self, shop: Shop, booked: dict[str, Any]) -> None:
    data = await shop.listed()
    assert [(o["id"], read_status(o, data["releasedEntryIds"]), o["journal_entry_id"]) for o in data["orders"]] == [
      (booked["released"][0], "to_book", booked["released"][1]),
      (booked["booked"][0], "booked", booked["booked"][1]),
      (booked["fresh"][0], "to_book", None),
    ]

  async def test_lists_the_released_order_among_the_unbooked_ones(self, shop: Shop, booked: dict[str, Any]) -> None:
    data = await shop.listed(booked="unbooked")
    assert [o["id"] for o in data["orders"]] == [booked["released"][0], booked["fresh"][0]]
    assert {read_status(o, data["releasedEntryIds"]) for o in data["orders"]} == {"to_book"}
    assert await shop.ids(booked="booked") == [booked["booked"][0]]

  async def test_filters_and_pages_newest_first_within_the_company(self, shop: Shop) -> None:
    dane = await shop.order(platform="shopify", customer_country="DK", order_date=date(2026, 8, 3))
    refund = await shop.order(row_type="refund", order_date=date(2026, 8, 2))
    swede = await shop.order(customer_country="SE", order_date=date(2026, 8, 1))
    await insert_order(shop.session, await make_company(shop.session, shop.user), shop.user)
    assert await shop.ids() == [dane, refund, swede]
    assert await shop.ids(platform="shopify") == await shop.ids(country="dk") == [dane]
    assert await shop.ids(row_type="refund") == [refund]
    assert await shop.ids(**{"from": "2026-08-02"}) == [dane, refund]
    assert await shop.ids(to="2026-08-02") == [refund, swede]
    page = await shop.listed(limit=1, offset=1)
    assert ([o["id"] for o in page["orders"]], page["total"]) == ([refund], 3)

  async def test_shows_fifty_unless_asked(self, shop: Shop) -> None:
    for _ in range(51):
      await shop.order()
    page = await shop.listed()
    assert (len(page["orders"]), page["total"]) == (50, 51)

  async def test_a_failed_read_is_said(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    assert refusal(await service.list_webshop_orders(shop.session, shop.company, {"from": "nope"}), "WEBSHOP_ORDER_READ_FAILED") is None

    async def unreadable(*_args: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(service, "read_released_webshop_bookings", unreadable)
    monkeypatch.setattr(service, "read_company_released_webshop_bookings", unreadable)
    refusal(await service.list_webshop_orders(shop.session, shop.company, {}), "WEBSHOP_ORDER_READ_FAILED")
    refusal(await service.list_webshop_orders(shop.session, shop.company, {"booked": "booked"}), "WEBSHOP_ORDER_READ_FAILED")


class TestGetWebshopOrder:
  async def test_says_to_book_for_an_order_its_storno_released(self, shop: Shop, booked: dict[str, Any]) -> None:
    data = (await shop.get(booked["released"][0]))["data"]
    assert (data["released"], data["order"]["journal_entry_id"]) == (True, booked["released"][1])
    assert webshop_order_booking_status(data["order"], released=data["released"]) == "to_book"
    assert [(await shop.get(booked[name][0]))["data"]["released"] for name in ("booked", "fresh")] == [False, False]

  async def test_suggests_what_the_dialog_prefills(self, shop: Shop) -> None:
    await shop.store_settings(payment_method_account_map='{"swish": {"mode": "book", "account": "1930"}}')
    data = (await shop.get(await shop.order(paid_date=date(2026, 8, 4), customer_country="DE")))["data"]
    lines = data["suggestion"].pop("lines")
    assert data["suggestion"] == {
      "entry_date": "2026-08-04",
      "fiscal_period_id": str(shop.period),
      "description": "Order 1001 (Swish)",
      "payment_account": "1930",
      "payment_account_mapped": True,
    }
    assert [(li["account_number"], li["debit_amount"], li["credit_amount"]) for li in lines] == [("1930", 500, 0), ("3001", 0, 400), ("2611", 0, 100)]
    assert [w["code"] for w in data["warnings"]] == ["country_outside_sweden"]

  async def test_has_no_lines_without_a_rate_and_no_period_outside_the_years(self, shop: Shop) -> None:
    day = date(2031, 1, 1)
    data = (await shop.get(await shop.order(currency="EUR", total_sek=None, exchange_rate=None, paid_date=None, order_date=day)))["data"]
    assert (data["suggestion"]["lines"], data["suggestion"]["fiscal_period_id"], data["suggestion"]["entry_date"]) == (None, None, "2031-01-01")

  async def test_refuses_an_order_of_another_company(self, shop: Shop) -> None:
    other = str(await insert_order(shop.session, await make_company(shop.session, shop.user), shop.user))
    assert refusal(await shop.get(other), "WEBSHOP_ORDER_NOT_FOUND") == {"webshop_order_id": other}


class TestBookWebshopOrderWithLinesDryRun:
  async def test_previews_booking_a_released_order_again_in_its_reversed_verifikats_fiscal_year(self, shop: Shop, booked: dict[str, Any]) -> None:
    order, reversed_entry = booked["released"]
    before = await shop.entries()
    outcome = await shop.book(order, dry_run=True)
    assert (outcome["ok"], outcome["dryRun"], outcome["preview"]["webshop_order_id"]) == (True, True, order)
    assert await shop.entries() == before
    assert str((await row(shop.session, "webshop_orders", order))["journal_entry_id"]) == reversed_entry

  async def test_refuses_a_released_order_dated_in_another_fiscal_year_as_the_commit_would(self, shop: Shop, booked: dict[str, Any]) -> None:
    order, reversed_entry = booked["released"]
    await insert_period(shop.session, shop.company, shop.user.id, start=date(2027, 1, 1), end=date(2027, 12, 31))
    for dry_run in (True, False):
      details = refusal(await shop.book(order, dry_run=dry_run, entry_date="2027-01-02"), "WEBSHOP_ORDER_REBOOK_OTHER_SERIES_OR_YEAR")
      assert details == {"journal_entry_id": reversed_entry, "voucher_series": "L", "fiscal_period_id": str(shop.period)}

  async def test_refuses_an_order_whose_verifikat_stands(self, shop: Shop, booked: dict[str, Any]) -> None:
    refusal(await shop.book(booked["booked"][0], dry_run=True), "WEBSHOP_ORDER_ALREADY_BOOKED")

  async def test_previews_the_verifikat_it_would_post(self, shop: Shop) -> None:
    order = await shop.order(customer_country="NO")
    preview = (await shop.book(order, dry_run=True))["preview"]
    entry = preview.pop("journal_entry")
    assert preview == {
      "webshop_order_id": order,
      "order_number": "1001",
      "platform": "woocommerce",
      "row_type": "order",
      "customer_country": "NO",
      "currency": "SEK",
      "total": 500,
      "total_sek": 500,
      "warnings": ["country_outside_sweden"],
      "will": "post this verifikat (source_type webshop_order) linked to the order, and archive the orderunderlag on it",
    }
    assert (entry["fiscal_period_id"], entry["entry_date"], entry["description"], entry["balanced"]) == (
      str(shop.period),
      "2026-08-01",
      "Order 1001 (Swish)",
      True,
    )
    named = await shop.book(order, dry_run=True, entry_date="2026-09-01", description="Egen text", fiscal_period_id=str(shop.period))
    assert (named["preview"]["journal_entry"]["entry_date"], named["preview"]["journal_entry"]["description"]) == ("2026-09-01", "Egen text")

  async def test_resolves_the_rate_without_storing_it(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await shop.order(currency="EUR", total=Decimal(100), total_sek=None, exchange_rate=None)

    async def fetched(*_args: Any) -> dict[str, Any]:
      return {"rate": 11.5}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetched)
    assert (await shop.book(order, dry_run=True))["preview"]["total_sek"] == 1150
    assert (await row(shop.session, "webshop_orders", order))["total_sek"] is None

    async def none(*_args: Any) -> None:
      return None

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", none)
    assert refusal(await shop.book(order, dry_run=True), "WEBSHOP_ORDER_FX_UNRESOLVED") == {"currency": "EUR"}

  @pytest.mark.parametrize(
    ("input_", "code"),
    [
      ({"lines": [line("1930", -500), line("3001", credit=-500)]}, "JOURNAL_LINE_NEGATIVE_AMOUNT"),
      ({"lines": [line("1930", 500), line("3001", credit=400)]}, "JOURNAL_ENTRY_NOT_BALANCED"),
      ({"entry_date": "2031-01-01"}, "FISCAL_PERIOD_NOT_FOUND"),
      ({"fiscal_period_id": str(uuid4())}, "FISCAL_PERIOD_NOT_FOUND"),
      ({"lines": [line("1930", 500), line("9876", credit=500)]}, "ACCOUNTS_NOT_IN_CHART"),
    ],
  )
  async def test_refuses_with_the_engines_typed_error(self, shop: Shop, input_: dict[str, Any], code: str) -> None:
    outcome = await shop.book(await shop.order(), dry_run=True, **input_)
    refusal(outcome, code)
    assert outcome["error"].code == code

  async def test_refuses_a_date_outside_the_named_period(self, shop: Shop) -> None:
    outcome = await shop.book(await shop.order(), dry_run=True, fiscal_period_id=str(shop.period), entry_date="2027-01-01")
    refusal(outcome, "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD")
    assert (outcome["error"].periodStart, outcome["error"].periodEnd) == ("2026-01-01", "2026-12-31")

  async def test_takes_a_prefill_account_the_commit_adds_to_the_chart(self, shop: Shop) -> None:
    # 1686 switched off in the chart: the engine alone would refuse it, the booking's own chart repair turns it on.
    await insert_account(shop.session, shop.company, shop.user.id, "1686")
    await shop.session.execute(text("UPDATE chart_of_accounts SET is_active = false WHERE account_number = '1686' AND company_id = :c"), {"c": shop.company})
    order, lines = await shop.order(), [line("1686", 500), line("3001", credit=500)]
    assert (await shop.book(order, dry_run=True, lines=lines))["ok"]
    assert (await shop.book(order, lines=lines))["ok"]

  async def test_refuses_behind_the_lock_date(self, shop: Shop) -> None:
    await insert(shop.session, "company_settings", company_id=shop.company, user_id=shop.user.id, bookkeeping_locked_through=date(2026, 8, 31))
    details = refusal(await shop.book(await shop.order(), dry_run=True), "PERIOD_LOCKED")
    assert details == {"reason": "company_lock_date_covers", "fiscal_period_id": str(shop.period), "entry_date": "2026-08-01"}

  async def test_refuses_an_unknown_and_an_unpaid_order(self, shop: Shop) -> None:
    unknown = str(uuid4())
    assert refusal(await shop.book(unknown, dry_run=True), "WEBSHOP_ORDER_NOT_FOUND") == {"webshop_order_id": unknown}
    outcome = await shop.book(await shop.order(is_paid=False), dry_run=True)
    assert outcome == {"ok": False, "code": "WEBSHOP_ORDER_NOT_PAID"}


class TestBookWebshopOrderWithLines:
  async def test_books_the_order_and_answers_its_verifikat(self, shop: Shop) -> None:
    order = await shop.order()
    outcome = await shop.book(order, voucher_series="L", notes="Från agenten")
    entry = await row(shop.session, "journal_entries", outcome["data"]["journal_entry_id"])
    assert outcome == {
      "ok": True,
      "created": True,
      "data": {
        "webshop_order_id": order,
        "journal_entry_id": str(entry["id"]),
        "voucher_series": "L",
        "voucher_number": 1,
        "entry_date": "2026-08-01",
        "underlag_archived": True,
      },
    }
    assert (entry["status"], entry["source_type"], entry["description"], entry["notes"]) == ("posted", "webshop_order", "Order 1001 (Swish)", "Från agenten")
    assert (await row(shop.session, "webshop_orders", order))["journal_entry_id"] == entry["id"]

  async def test_says_when_the_underlag_was_not_archived(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = order_underlag.archive_webshop_order_underlag

    async def failing(session: AsyncSession, **columns: Any) -> Any:
      return await archive(session, **columns | {"company_id": str(uuid4())})

    monkeypatch.setattr(order_underlag, "archive_webshop_order_underlag", failing)
    outcome = await shop.book(await shop.order())
    assert (outcome["ok"], outcome["data"]["underlag_archived"]) == (True, False)
    assert [w["code"] for w in outcome["warnings"]] == ["WEBSHOP_ORDER_UNDERLAG_NOT_ARCHIVED"]

  async def test_a_failed_commit_answers_in_swedish(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def commit(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(posting_port, "commit_journal_entry", commit)
    order = await shop.order()
    outcome = await shop.book(order)
    refusal(outcome, "WEBSHOP_ORDER_BOOKING_FAILED")
    assert outcome["messageSv"]
    assert (await row(shop.session, "webshop_orders", order))["journal_entry_id"] is None

  @pytest.mark.parametrize(
    ("answer", "expected"),
    [
      ({"kind": "not_found"}, {"code": "WEBSHOP_ORDER_NOT_FOUND"}),
      ({"kind": "not_bookable", "failure": {"code": "WEBSHOP_ORDER_NOT_PAID"}}, {"code": "WEBSHOP_ORDER_NOT_PAID"}),
      ({"kind": "fx_unresolved", "currency": "EUR"}, {"code": "WEBSHOP_ORDER_FX_UNRESOLVED", "details": {"currency": "EUR"}}),
      ({"kind": "claimed_elsewhere"}, {"code": "WEBSHOP_ORDER_ALREADY_BOOKED"}),
      ({"kind": "claim_error", "error": RuntimeError("boom")}, {"code": "WEBSHOP_ORDER_BOOKING_FAILED"}),
    ],
  )
  async def test_translates_a_booking_lost_after_the_checks(
    self, shop: Shop, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], expected: dict[str, Any]
  ) -> None:
    async def lost(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
      return {"ok": False, **answer}

    monkeypatch.setattr(service, "book_webshop_order", lost)
    assert await shop.book(await shop.order()) == {"ok": False, **expected}


class TestTheBankRowThatPaidTheOrder:
  @pytest_asyncio.fixture
  async def bank_row(self, shop: Shop) -> str:
    cash = await insert_cash_account(shop.session, shop.company)
    paid = {"amount": 500, "tx_date": date(2026, 8, 1), "description": "Swish 1001", "cash_account_id": cash}
    return str(await insert_transaction(shop.session, shop.company, shop.user.id, **paid))

  async def test_the_dry_run_shows_the_row_and_links_nothing(self, shop: Shop, bank_row: str) -> None:
    preview = (await shop.book(await shop.order(), dry_run=True, transaction_id=bank_row))["preview"]
    assert {key: value for key, value in preview.items() if key.startswith(("transaction", "bank"))} == {
      "transaction_id": bank_row,
      "transaction_date": "2026-08-01",
      "transaction_amount": 500,
      "transaction_currency": "SEK",
      "transaction_description": "Swish 1001",
      "bank_account": "1930",
    }
    assert preview["will"].endswith("and link the bank transaction to it")
    assert (await row(shop.session, "transactions", bank_row))["journal_entry_id"] is None

  async def test_a_row_that_is_not_the_payment_is_refused_before_anything_posts(self, shop: Shop, bank_row: str) -> None:
    order = await shop.order(total=Decimal(499), total_sek=Decimal(499))
    for dry_run in (True, False):
      details = refusal(await shop.book(order, dry_run=dry_run, transaction_id=bank_row), "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH")
      assert details["transaction_id"] == bank_row
    assert await shop.entries() == 0

  async def test_books_the_order_then_links_the_row(self, shop: Shop, bank_row: str) -> None:
    outcome = await shop.book(await shop.order(), transaction_id=bank_row)
    assert outcome["data"]["transaction_link"] == {"transaction_id": bank_row, "linked": True, "refusal": None}
    assert "warnings" not in outcome
    assert str((await row(shop.session, "transactions", bank_row))["journal_entry_id"]) == outcome["data"]["journal_entry_id"]

  async def test_a_refused_link_leaves_the_booking_standing_and_says_why(self, shop: Shop, bank_row: str, monkeypatch: pytest.MonkeyPatch) -> None:
    said = {"code": "BOOKING_REVIEW_REQUIRED", "message_sv": "En person måste bokföra raden.", "message_en": "A person must book the row."}

    async def refused(*_args: Any) -> dict[str, Any]:
      return {"transaction_id": bank_row, "linked": False, **said}

    monkeypatch.setattr(service.order_bank_row, "link_order_bank_row", refused)
    outcome = await shop.book(await shop.order(), transaction_id=bank_row)
    assert outcome["data"]["transaction_link"] == {"transaction_id": bank_row, "linked": False, "refusal": said}
    assert (await row(shop.session, "journal_entries", outcome["data"]["journal_entry_id"]))["status"] == "posted"
    assert outcome["warnings"] == [
      {
        "code": "WEBSHOP_ORDER_TRANSACTION_NOT_LINKED",
        "message_sv": "Verifikatet bokfördes, men banktransaktionen kopplades inte till det: En person måste bokföra raden. "
        + "Koppla transaktionen till verifikatet när det är åtgärdat.",
        "message_en": "The voucher was booked, but the bank transaction was not linked to it: A person must book the row. "
        + "Link it with gnubok_link_transaction_to_journal_entry once that is resolved.",
      }
    ]
