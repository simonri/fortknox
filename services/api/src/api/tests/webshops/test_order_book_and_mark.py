"""Ports of src/app/api/webshop-orders/__tests__/book.test.ts (31) and mark-booked.test.ts (32), through the routes.

The TS mocked the engine, the chart repair and the underlag; here an order is booked for real, so the verifikat, its
series, the added accounts and the archived PDF are read back. A lost race is a competing write inside the flow."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import document_service, engine, posting_port, storno_service
from api.currency import riksbanken
from api.models.user import User
from api.tests.fixtures.pg import insert_transaction, scalar
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.tests.salary.conftest import as_viewer, refuse
from api.tests.webshops.conftest import row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import book_order, endpoints, order_underlag
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARKED = datetime(2026, 8, 1, tzinfo=UTC)
BANK_LINES = (("1930", Decimal(500), 0), ("3001", 0, Decimal(500)))


class Shop:
  """The test user's company with a 2026 period and the accounts of the booked lines."""

  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.client, self.session, self.company, self.user, self.period = client, session, company, user, period

  def body(self, **overrides: Any) -> dict[str, Any]:
    lines = [("1930", 500, 0), ("3001", 0, 400), ("2611", 0, 100)]
    return {
      "fiscal_period_id": str(self.period),
      "entry_date": "2026-08-01",
      "description": "Order 1001 (Swish)",
      "lines": [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in lines],
      **overrides,
    }

  async def order(self, **overrides: Any) -> UUID:
    return await insert_order(self.session, self.company, self.user, **overrides)

  async def book(self, order_id: Any, body: Any = None) -> httpx.Response:
    return await self.client.post(f"/webshop-orders/{order_id}/book", json=self.body() if body is None else body)

  async def mark(self, order_id: Any, **body: Any) -> httpx.Response:
    return await self.client.post(f"/webshop-orders/{order_id}/mark-booked", json=body)

  async def unmark(self, order_id: Any) -> httpx.Response:
    return await self.client.delete(f"/webshop-orders/{order_id}/mark-booked")

  async def entry(self, **columns: Any) -> UUID:
    return (await insert_entry(self.session, self.company, self.user.id, self.period, BANK_LINES, **columns))[0]

  async def invoice(self) -> UUID:
    return await insert_invoice(self.session, self.company, self.user.id)

  async def feed_row(self, **columns: Any) -> UUID:
    ignored = columns.pop("is_ignored", False)
    transaction = await insert_transaction(self.session, self.company, self.user.id, amount=500, **columns)
    await self.session.execute(text("UPDATE transactions SET is_ignored = :i WHERE id = :id"), {"i": ignored, "id": transaction})
    return transaction

  async def entries(self) -> list[str]:
    return list(
      (await self.session.execute(text("SELECT status FROM journal_entries WHERE company_id = :c ORDER BY created_at, status"), {"c": self.company})).scalars()
    )

  async def stored(self, order_id: Any) -> dict[str, Any]:
    return await row(self.session, "webshop_orders", order_id)


@pytest_asyncio.fixture
async def shop(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> Shop:
  period = await insert_period(session, company, user.id)
  for account in ("1930", "3001", "2611"):
    await insert_account(session, company, user.id, account)
  return Shop(client, session, company, user, period)


def refusal(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
  assert (response.status_code, response.json()["error"]["code"]) == (status, code)
  return response.json()["error"].get("details") or {}


def after_draft(monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[Any]]) -> None:
  """`act` lands between the draft and the claim: another request got there first."""
  draft = posting_port.draft_journal_entry

  async def drafted(*args: Any, **kwargs: Any) -> Any:
    entry = await draft(*args, **kwargs)
    await act()
    return entry

  monkeypatch.setattr(posting_port, "draft_journal_entry", drafted)


def failing_commit(monkeypatch: pytest.MonkeyPatch) -> None:
  async def commit(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("period locked")

  monkeypatch.setattr(posting_port, "commit_journal_entry", commit)


class TestBook:
  async def test_401_when_not_authenticated(self, app: FastAPI, shop: Shop) -> None:
    order = await shop.order()
    assert (await anonymous(app, "POST", f"/webshop-orders/{order}/book", json=shop.body())).status_code == 401
    assert await shop.entries() == []

  async def test_403_for_a_viewer(self, shop: Shop) -> None:
    order = await shop.order()
    await as_viewer(shop.session, shop.company, shop.user)
    assert (await shop.book(order)).status_code == 403
    assert await shop.entries() == []

  async def test_400_on_an_invalid_body(self, shop: Shop) -> None:
    assert (await shop.book(await shop.order(), {"fiscal_period_id": str(shop.period)})).status_code == 400

  async def test_404_when_the_order_does_not_exist_for_the_company(self, shop: Shop) -> None:
    for order_id in (uuid4(), "order-1"):
      refusal(await shop.book(order_id), 404, "WEBSHOP_ORDER_NOT_FOUND")

  async def test_409_when_already_booked(self, shop: Shop) -> None:
    entry = await shop.entry()
    details = refusal(await shop.book(await shop.order(journal_entry_id=entry)), 409, "WEBSHOP_ORDER_ALREADY_BOOKED")
    assert details == {"journal_entry_id": str(entry)}

  async def test_409_when_linked_to_an_invoice(self, shop: Shop) -> None:
    invoice = await shop.invoice()
    details = refusal(await shop.book(await shop.order(invoice_id=invoice)), 409, "WEBSHOP_ORDER_ALREADY_INVOICED")
    assert details == {"invoice_id": str(invoice)}

  @pytest.mark.parametrize(("voided", "code"), [(False, "WEBSHOP_ORDER_MANUALLY_BOOKED"), (True, "WEBSHOP_ORDER_VOIDED")])
  async def test_409_when_marked_as_booked_outside_or_voided(self, shop: Shop, voided: bool, code: str) -> None:
    refusal(await shop.book(await shop.order(manually_booked_at=MARKED, manually_voided=voided)), 409, code)
    assert await shop.entries() == []

  @pytest.mark.parametrize("change", ["manually_booked_at = now()", "journal_entry_id = :entry", "invoice_id = :invoice"])
  async def test_409_and_cancels_the_draft_when_another_request_wins_the_claim(self, shop: Shop, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    order = await shop.order()
    params = {"entry": await shop.entry(), "invoice": await shop.invoice()}
    params = {name: value for name, value in params.items() if f":{name}" in change}

    async def raced() -> None:
      await shop.session.execute(text(f"UPDATE webshop_orders SET {change} WHERE id = :id"), {"id": order, **params})

    after_draft(monkeypatch, raced)
    refusal(await shop.book(order), 409, "WEBSHOP_ORDER_ALREADY_BOOKED")
    # The loser's draft took no number.
    assert sorted(await shop.entries()) == ["cancelled", "posted"]

  async def test_409_for_unpaid_orders(self, shop: Shop) -> None:
    refusal(await shop.book(await shop.order(is_paid=False, paid_date=None)), 409, "WEBSHOP_ORDER_NOT_PAID")

  async def test_409_when_the_legacy_feed_transaction_is_still_open(self, shop: Shop) -> None:
    transaction = await shop.feed_row()
    details = refusal(await shop.book(await shop.order(legacy_transaction_id=transaction)), 409, "WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN")
    assert details == {"transaction_id": str(transaction)}
    assert await shop.entries() == []

  async def test_409_when_the_legacy_feed_transaction_is_already_booked(self, shop: Shop) -> None:
    entry = await shop.entry()
    transaction = await shop.feed_row(journal_entry_id=entry)
    details = refusal(await shop.book(await shop.order(legacy_transaction_id=transaction)), 409, "WEBSHOP_ORDER_LEGACY_TRANSACTION_BOOKED")
    assert details == {"transaction_id": str(transaction), "journal_entry_id": str(entry)}

  async def test_books_when_the_legacy_feed_transaction_was_ignored(self, shop: Shop) -> None:
    # The 409's message, honored.
    transaction = await shop.feed_row(is_ignored=True)
    assert (await shop.book(await shop.order(legacy_transaction_id=transaction))).status_code == 200

  async def test_ensures_the_prefill_accounts_exist_in_the_chart(self, shop: Shop) -> None:
    # The seeded chart has neither 1686, 3740 nor 3004: a fresh company hit AccountsNotInChartError on its first Bokför.
    lines = [("1686", 500, 0), ("3004", 0, "499.75"), ("3740", 0, "0.25")]
    body = shop.body(lines=[{"account_number": a, "debit_amount": float(d), "credit_amount": float(c)} for a, d, c in lines])
    await insert_account(shop.session, shop.company, shop.user.id, "3740", is_active=False)
    assert (await shop.book(await shop.order(), body)).status_code == 200
    chart = await shop.session.execute(
      text("SELECT account_number, account_name, is_active FROM chart_of_accounts WHERE company_id = :c AND account_number IN ('1686', '3004', '3740')"),
      {"c": shop.company},
    )
    accounts = {r.account_number: (r.account_name, r.is_active) for r in chart}
    assert accounts["1686"] == ("Fordringar för kontokort och kuponger", True)
    assert set(accounts) == {"1686", "3004", "3740"}
    assert all(active for _, active in accounts.values())

  async def test_an_account_the_user_typed_is_never_added(self, shop: Shop) -> None:
    body = shop.body()
    body["lines"][0]["account_number"] = "1999"
    response = await shop.book(await shop.order(), body)
    assert response.status_code == 400
    assert "1999" in response.text
    assert await scalar(shop.session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c AND account_number = '1999'", c=shop.company) == 0

  async def test_422_when_a_foreign_order_has_no_rate_and_the_retry_fails(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_rate(*_args: Any) -> None:
      return None

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", no_rate)
    details = refusal(await shop.book(await shop.order(currency="EUR", total_sek=None, exchange_rate=None)), 422, "WEBSHOP_ORDER_FX_UNRESOLVED")
    assert details == {"currency": "EUR"}

  async def test_the_booking_time_rate_is_fetched_for_the_paid_day_and_stored(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[Any, ...]] = []

    async def fetched(currency: str, day: Any, _session: Any) -> dict[str, Any]:
      asked.append((currency, day))
      return {"currency": currency, "rate": Decimal("11.25"), "date": day}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetched)
    order = await shop.order(currency="eur", total=Decimal("61.20"), total_sek=None, exchange_rate=None, order_date=date(2026, 7, 30))
    assert (await shop.book(order)).status_code == 200
    assert asked == [("EUR", "2026-08-01")]
    stored = await shop.stored(order)
    assert (stored["total_sek"], stored["exchange_rate"]) == (Decimal("688.50"), Decimal("11.25"))

  async def test_a_dry_run_resolves_the_rate_without_storing_it(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetched(currency: str, day: Any, _session: Any) -> dict[str, Any]:
      return {"currency": currency, "rate": Decimal(10), "date": day}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetched)
    order_id = await shop.order(currency="EUR", total_sek=None, exchange_rate=None)
    order = await book_order.load_webshop_order(shop.session, shop.company, str(order_id))
    assert order is not None
    resolved = await book_order.resolve_order_fx(shop.session, shop.company, order, persist=False)
    assert resolved is not None and resolved["total_sek"] == 5000
    assert (await shop.stored(order_id))["total_sek"] is None

  async def test_books_the_order_as_one_posted_verifikat_with_its_underlag(self, shop: Shop) -> None:
    order = await shop.order()
    response = await shop.book(order, shop.body(notes="Anteckning"))
    assert response.status_code == 200
    body = response.json()
    assert (body["success"], body["underlag_archived"], body["data"]["id"]) == (True, True, body["journal_entry_id"])
    entry = await row(shop.session, "journal_entries", body["journal_entry_id"])
    assert (entry["status"], entry["source_type"], entry["source_id"], entry["fiscal_period_id"], entry["notes"]) == (
      "posted",
      "webshop_order",
      order,
      shop.period,
      "Anteckning",
    )
    assert str((await shop.stored(order))["journal_entry_id"]) == body["journal_entry_id"]
    # The orderunderlag is archived on the committed verifikat (#1881).
    document = (await shop.session.execute(text("SELECT * FROM document_attachments WHERE journal_entry_id = :e"), {"e": entry["id"]})).mappings().one()
    assert (document["file_name"], document["upload_source"], document["mime_type"], document["link_basis"]) == (
      "Orderunderlag_1001_2026-08-01.pdf",
      "system",
      "application/pdf",
      "system_derived",
    )

  async def test_a_failed_underlag_archive_never_breaks_the_booking(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def upload(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("storage down")

    monkeypatch.setattr(document_service, "upload_document", upload)
    response = await shop.book(await shop.order())
    assert response.status_code == 200
    assert (response.json()["success"], response.json()["underlag_archived"]) == (True, False)
    assert await shop.entries() == ["posted"]

  async def test_unlinks_and_cancels_the_draft_when_the_commit_fails(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    archived: list[Any] = []

    async def archive(*args: Any, **_kwargs: Any) -> None:
      archived.append(args)

    monkeypatch.setattr(order_underlag, "archive_webshop_order_underlag", archive)
    failing_commit(monkeypatch)
    order = await shop.order()
    assert (await shop.book(order)).status_code == 400
    assert (await shop.stored(order))["journal_entry_id"] is None
    assert await shop.entries() == ["cancelled"]
    assert archived == []

  async def test_a_refused_draft_answers_the_engines_typed_error(self, shop: Shop) -> None:
    body = shop.body()
    body["lines"][0]["debit_amount"] = 400
    order = await shop.order()
    refusal(await shop.book(order, body), 400, "JOURNAL_ENTRY_NOT_BALANCED")
    assert (await shop.stored(order))["journal_entry_id"] is None

  async def test_books_a_refund_row_whose_parent_is_not_invoiced(self, shop: Shop) -> None:
    parent = await shop.order()
    refund = await shop.order(row_type="refund", parent_order_id=parent, total=Decimal(-500), total_sek=Decimal(-500), is_paid=False)
    assert (await shop.book(refund)).status_code == 200

  async def test_refuses_a_refund_row_whose_parent_was_invoiced_or_voided(self, shop: Shop) -> None:
    invoice = await shop.invoice()
    for parent_columns, code in (
      ({"invoice_id": invoice}, "WEBSHOP_ORDER_REFUND_PARENT_INVOICED"),
      ({"manually_booked_at": MARKED, "manually_voided": True}, "WEBSHOP_ORDER_REFUND_PARENT_VOIDED"),
    ):
      parent = await shop.order(**parent_columns)
      refund = await shop.order(row_type="refund", parent_order_id=parent, total=Decimal(-500))
      refusal(await shop.book(refund), 409, code)


class TestBookAReleasedOrder:
  """An order a plain storno released from its verifikat, booked in series L."""

  @pytest_asyncio.fixture
  async def released(self, shop: Shop) -> tuple[UUID, str]:
    order = await shop.order()
    response = await shop.book(order, shop.body(voucher_series="L"))
    entry = response.json()["journal_entry_id"]
    await engine.reverse_entry(shop.session, shop.company, shop.user.id, entry)
    return order, entry

  async def test_books_it_again_in_the_reversed_verifikats_series(self, shop: Shop, released: tuple[UUID, str]) -> None:
    order, reversed_entry = released
    response = await shop.book(order)
    assert response.status_code == 200
    entry = await row(shop.session, "journal_entries", response.json()["journal_entry_id"])
    assert (entry["voucher_series"], entry["voucher_number"], entry["status"]) == ("L", 3, "posted")
    assert str(entry["id"]) != reversed_entry
    assert (await shop.stored(order))["journal_entry_id"] == entry["id"]

  async def test_gives_the_order_its_reversed_verifikat_back_when_the_commit_fails(
    self, shop: Shop, released: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    order, reversed_entry = released
    failing_commit(monkeypatch)
    assert (await shop.book(order)).status_code == 400
    assert str((await shop.stored(order))["journal_entry_id"]) == reversed_entry

  async def test_refuses_another_fiscal_year_or_series(self, shop: Shop, released: tuple[UUID, str]) -> None:
    order, reversed_entry = released
    other_year = await insert_period(shop.session, shop.company, shop.user.id, start=date(2027, 1, 1), end=date(2027, 12, 31))
    before = await shop.entries()
    for body in (shop.body(fiscal_period_id=str(other_year), entry_date="2027-01-01"), shop.body(voucher_series="A")):
      details = refusal(await shop.book(order, body), 409, "WEBSHOP_ORDER_REBOOK_OTHER_SERIES_OR_YEAR")
      assert details == {"journal_entry_id": reversed_entry, "voucher_series": "L", "fiscal_period_id": str(shop.period)}
    assert await shop.entries() == before

  async def test_stays_booked_when_a_rattelse_replaced_the_verifikat(self, shop: Shop) -> None:
    order = await shop.order()
    entry = (await shop.book(order)).json()["journal_entry_id"]
    lines = [{"account_number": "1930", "debit_amount": 400, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 400}]
    await storno_service.correct_entry(shop.session, shop.company, shop.user.id, entry, lines)
    refusal(await shop.book(order), 409, "WEBSHOP_ORDER_ALREADY_BOOKED")

  async def test_cancels_the_draft_when_the_freeze_trigger_refuses_the_claim(
    self, shop: Shop, released: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The storno deleted after the read: the verifikat is posted again and the journal link immutable.
    order, reversed_entry = released

    async def refused() -> None:
      await refuse(shop.session, "webshop_orders", "BEFORE UPDATE", "webshop_orders row is booked; the journal link is immutable (use storno)", "P0001")

    after_draft(monkeypatch, refused)
    response = await shop.book(order)
    assert response.status_code == 500
    assert isinstance(response.json()["error"], str)
    assert (await shop.entries()).count("cancelled") == 1
    assert str((await shop.stored(order))["journal_entry_id"]) == reversed_entry

  async def test_a_verifikat_that_cannot_be_read_books_nothing(self, shop: Shop, released: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(*_args: Any) -> Any:
      raise RuntimeError("statement timeout")

    before = await shop.entries()
    monkeypatch.setattr(book_order, "read_released_webshop_bookings", unread)
    refusal(await shop.book(released[0]), 500, "WEBSHOP_ORDER_READ_FAILED")
    assert await shop.entries() == before


class TestMarkBooked:
  async def test_401_when_not_authenticated(self, app: FastAPI, shop: Shop) -> None:
    url = f"/webshop-orders/{await shop.order()}/mark-booked"
    for method, sent in (("POST", {}), ("POST", {"voided": True}), ("DELETE", None)):
      assert (await anonymous(app, method, url, json=sent)).status_code == 401

  async def test_403_for_a_viewer(self, shop: Shop) -> None:
    order = await shop.order()
    await as_viewer(shop.session, shop.company, shop.user)
    assert (await shop.mark(order)).status_code == 403
    assert (await shop.unmark(order)).status_code == 403

  async def test_400_on_an_invalid_journal_entry_id_or_a_void_that_names_one(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled")
    assert (await shop.mark(order, journal_entry_id="not-a-uuid")).status_code == 400
    assert (await shop.mark(order, voided=True, journal_entry_id=str(uuid4()))).status_code == 400

  @pytest.mark.parametrize("body", [{}, {"voided": True}])
  async def test_404_when_the_order_does_not_exist_for_the_company(self, shop: Shop, body: dict[str, Any]) -> None:
    for order_id in (uuid4(), "order-1"):
      refusal(await shop.mark(order_id, **body), 404, "WEBSHOP_ORDER_NOT_FOUND")

  @pytest.mark.parametrize("body", [{}, {"voided": True}])
  async def test_409_when_booked_or_invoiced_through_the_integration(self, shop: Shop, body: dict[str, Any]) -> None:
    refusal(await shop.mark(await shop.order(status="cancelled", journal_entry_id=await shop.entry()), **body), 409, "WEBSHOP_ORDER_ALREADY_BOOKED")
    refusal(await shop.mark(await shop.order(status="cancelled", invoice_id=await shop.invoice()), **body), 409, "WEBSHOP_ORDER_ALREADY_INVOICED")

  async def test_a_bare_re_mark_is_idempotent(self, shop: Shop) -> None:
    order = await shop.order(manually_booked_at=MARKED)
    response = await shop.mark(order)
    assert response.json() == {"success": True, "already_marked": True}
    assert (await shop.stored(order))["manually_booked_at"] == MARKED

  async def test_re_marking_with_a_verifikat_updates_the_link(self, shop: Shop) -> None:
    order, entry = await shop.order(manually_booked_at=MARKED), await shop.entry()
    response = await shop.mark(order, journal_entry_id=str(entry))
    assert response.json() == {"success": True, "already_marked": True, "link_updated": True}
    stored = await shop.stored(order)
    assert (stored["manually_booked_journal_entry_id"], stored["manually_booked_at"]) == (entry, MARKED)

  @pytest.mark.parametrize("body", [{}, {"voided": True}])
  async def test_refuses_while_the_legacy_feed_transaction_is_open(self, shop: Shop, body: dict[str, Any]) -> None:
    transaction = await shop.feed_row()
    order = await shop.order(status="cancelled", legacy_transaction_id=transaction)
    details = refusal(await shop.mark(order, **body), 409, "WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN")
    assert details == {"transaction_id": str(transaction)}
    assert (await shop.stored(order))["manually_booked_at"] is None

  @pytest.mark.parametrize("body", [{}, {"voided": True}])
  async def test_marks_when_the_feed_row_is_ignored_or_booked(self, shop: Shop, body: dict[str, Any]) -> None:
    for transaction in (await shop.feed_row(is_ignored=True), await shop.feed_row(journal_entry_id=await shop.entry())):
      assert (await shop.mark(await shop.order(status="cancelled", legacy_transaction_id=transaction), **body)).status_code == 200

  async def test_a_void_waits_when_the_legacy_feed_cannot_be_read(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled", legacy_transaction_id=await shop.feed_row(is_ignored=True))
    await shop.session.execute(text("ALTER VIEW open_bank_rows RENAME TO open_bank_rows_gone"))
    # A failed read is not "no open row". (The missing view classifies as a 404; a timeout is a 500.)
    assert (await shop.mark(order, voided=True)).status_code >= 400
    assert (await shop.stored(order))["manually_booked_at"] is None

  async def test_marks_the_row_with_who_and_when(self, shop: Shop) -> None:
    order = await shop.order()
    response = await shop.mark(order)
    assert (response.status_code, response.json()) == (200, {"success": True})
    stored = await shop.stored(order)
    assert abs((datetime.now(UTC) - stored["manually_booked_at"]).total_seconds()) < 60
    assert (stored["manually_booked_by"], stored["manually_booked_journal_entry_id"], stored["manually_voided"]) == (shop.user.id, None, False)

  async def test_links_a_posted_verifikat(self, shop: Shop) -> None:
    order, entry = await shop.order(), await shop.entry()
    assert (await shop.mark(order, journal_entry_id=str(entry))).status_code == 200
    assert (await shop.stored(order))["manually_booked_journal_entry_id"] == entry

  async def test_refuses_a_verifikat_that_is_missing_or_not_posted(self, shop: Shop) -> None:
    order, missing, draft = await shop.order(), str(uuid4()), str(await shop.entry(status="draft"))
    refusal(await shop.mark(order, journal_entry_id=missing), 404, "WEBSHOP_ORDER_MARK_ENTRY_NOT_FOUND")
    details = refusal(await shop.mark(order, journal_entry_id=draft), 409, "WEBSHOP_ORDER_MARK_ENTRY_NOT_POSTED")
    assert details == {"journal_entry_id": draft, "status": "draft"}
    assert (await shop.stored(order))["manually_booked_at"] is None

  @pytest.mark.parametrize(
    ("body", "change", "code"),
    [
      ({}, "manually_booked_at = now()", "WEBSHOP_ORDER_ALREADY_BOOKED"),
      ({}, "invoice_id = :invoice", "WEBSHOP_ORDER_ALREADY_BOOKED"),
      ({}, "journal_entry_id = :entry", "WEBSHOP_ORDER_ALREADY_BOOKED"),
      ({"voided": True}, "manually_booked_at = now()", "WEBSHOP_ORDER_VOID_RACED"),
      ({"voided": True}, "status = 'processing'", "WEBSHOP_ORDER_VOID_RACED"),
      ({"voided": True}, "refunded_total = 499", "WEBSHOP_ORDER_VOID_RACED"),
    ],
  )
  async def test_409_when_the_row_changed_since_the_read(
    self, shop: Shop, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], change: str, code: str
  ) -> None:
    order = await shop.order(status="cancelled")
    params = {"entry": await shop.entry(), "invoice": await shop.invoice()}
    params = {name: value for name, value in params.items() if f":{name}" in change}

    async def load(*args: Any) -> Any:
      loaded = await book_order.load_webshop_order(*args)
      await shop.session.execute(text(f"UPDATE webshop_orders SET {change} WHERE id = :id"), {"id": order, **params})
      return loaded

    monkeypatch.setattr(endpoints, "load_webshop_order", load)
    refusal(await shop.mark(order, **body), 409, code)
    assert (await shop.stored(order))["manually_booked_by"] is None

  async def test_a_failed_write_answers_the_error(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled")
    await refuse(shop.session, "webshop_orders")
    for response in (await shop.mark(order), await shop.mark(order, voided=True), await shop.unmark(order)):
      assert response.status_code >= 400
      assert response.json()["error"]["code"]


class TestVoid:
  async def test_voids_a_cancelled_order(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled")
    response = await shop.mark(order, voided=True)
    assert (response.status_code, response.json()) == (200, {"success": True})
    stored = await shop.stored(order)
    assert (stored["manually_voided"], stored["manually_booked_by"], stored["manually_booked_journal_entry_id"]) == (True, shop.user.id, None)
    assert stored["manually_booked_at"] is not None

  async def test_refuses_an_order_the_store_does_not_report_cancelled(self, shop: Shop) -> None:
    order = await shop.order()
    assert refusal(await shop.mark(order, voided=True), 409, "WEBSHOP_ORDER_NOT_CANCELLED") == {"status": "processing"}
    assert (await shop.stored(order))["manually_voided"] is False

  async def test_refuses_a_refund_row(self, shop: Shop) -> None:
    refund = await shop.order(row_type="refund", status="cancelled", parent_order_id=await shop.order(), total=Decimal(-500))
    refusal(await shop.mark(refund, voided=True), 409, "WEBSHOP_ORDER_NOT_CANCELLED")

  async def test_refuses_a_cancelled_order_the_store_refunded_money_on(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled", refunded_total=Decimal(499))
    assert refusal(await shop.mark(order, voided=True), 409, "WEBSHOP_ORDER_CANCELLED_WITH_REFUND") == {"refunded_total": 499}

  async def test_refuses_an_order_already_marked_as_booked_outside(self, shop: Shop) -> None:
    refusal(await shop.mark(await shop.order(status="cancelled", manually_booked_at=MARKED), voided=True), 409, "WEBSHOP_ORDER_MANUALLY_BOOKED")

  async def test_is_idempotent_for_an_order_already_voided(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled", manually_booked_at=MARKED, manually_voided=True)
    assert (await shop.mark(order, voided=True)).json() == {"success": True, "already_marked": True}
    assert (await shop.stored(order))["manually_booked_at"] == MARKED

  async def test_refuses_marking_a_voided_order_as_booked_or_linking_a_verifikat(self, shop: Shop) -> None:
    order = await shop.order(status="cancelled", manually_booked_at=MARKED, manually_voided=True)
    refusal(await shop.mark(order), 409, "WEBSHOP_ORDER_VOIDED")
    refusal(await shop.mark(order, journal_entry_id=str(await shop.entry())), 409, "WEBSHOP_ORDER_VOIDED")


class TestUnmark:
  async def test_404_when_the_order_does_not_exist_for_the_company(self, shop: Shop) -> None:
    refusal(await shop.unmark(uuid4()), 404, "WEBSHOP_ORDER_NOT_FOUND")

  async def test_clears_the_mark(self, shop: Shop) -> None:
    for mark in ({"manually_booked_journal_entry_id": await shop.entry()}, {"manually_voided": True}):
      order = await shop.order(manually_booked_at=MARKED, manually_booked_by=shop.user.id, **mark)
      response = await shop.unmark(order)
      assert (response.status_code, response.json()) == (200, {"success": True})
      stored = await shop.stored(order)
      cleared = [stored[c] for c in ("manually_booked_at", "manually_booked_by", "manually_booked_journal_entry_id", "manually_voided")]
      assert cleared == [None, None, None, False]
