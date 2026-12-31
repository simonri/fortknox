"""Port of src/lib/webshop-orders/__tests__/ingest.test.ts (webshops.api.05's, ported early by webshops.api.02).

The TS queued Supabase answers; here the stored rows are real, each upsert is read back, and the freeze trigger runs. Riksbanken is
the double: 11.5 for EUR, no rate for anything else."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.currency import riksbanken
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import ingest
from api.webshop_orders.ingest import remove_webshop_orders, upsert_webshop_orders
from api.webshop_orders.types import WebshopOrderRemovalResult, WebshopOrderUpsert, WebshopOrderUpsertResult
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ORDER_ID = "woo_butik.example.se_order_1001"
SECOND_ID = "woo_butik.example.se_order_1002"
REFUND_ID = "woo_butik.example.se_refund_77"
CONNECTION = str(uuid4())
VAT = [{"rate": Decimal(25), "net": Decimal(400), "tax": Decimal(100)}]
MARKED: dict[str, Any] = {"manually_booked_at": datetime(2026, 8, 10, tzinfo=UTC)}
"""A frozen row: marked as booked. A booked or invoiced one freezes the same way (test_each_kind_of_frozen_row_...)."""


def make_upsert(**overrides: Any) -> WebshopOrderUpsert:
  return {  # type: ignore[return-value]
    "platform": "woocommerce",
    "store_scope": "butik.example.se",
    "store_label": "Butiken",
    "connection_id": CONNECTION,
    "row_type": "order",
    "parent_external_id": None,
    "external_id": ORDER_ID,
    "platform_order_id": "1001",
    "order_number": "1001",
    "status": "processing",
    "is_paid": True,
    "order_date": "2026-08-01",
    "paid_date": "2026-08-01",
    "currency": "SEK",
    "total": Decimal(500),
    "total_tax": Decimal(100),
    "vat_breakdown": VAT,
    "line_items": [],
    "customer_name": "Test Person",
    "customer_company": None,
    "customer_email": "test@example.se",
    "customer_orgnr": None,
    "customer_country": "SE",
    "payment_method": "swish",
    "payment_method_title": "Swish",
    "gateway_reference": None,
    "refunded_total": Decimal(0),
    **overrides,
  }


def make_refund(**overrides: Any) -> WebshopOrderUpsert:
  refund = {
    "row_type": "refund",
    "parent_external_id": ORDER_ID,
    "external_id": REFUND_ID,
    "platform_order_id": "77",
    "total": Decimal(-500),
    "total_tax": Decimal(-100),
  }
  return make_upsert(**(refund | overrides))


class Shop:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def store(self, **overrides: Any) -> UUID:
    """The row an earlier sync stored from make_upsert()."""
    stored = {
      "external_id": ORDER_ID,
      "connection_id": CONNECTION,
      "customer_name": "Test Person",
      "customer_email": "test@example.se",
      "customer_country": "SE",
      "line_items": [],
    }
    return await insert_order(self.session, self.company, self.user, **(stored | overrides))

  async def upsert(self, *rows: WebshopOrderUpsert) -> WebshopOrderUpsertResult:
    return await upsert_webshop_orders(self.session, self.company, self.user.id, rows)

  async def remove(self, *external_ids: str) -> WebshopOrderRemovalResult:
    return await remove_webshop_orders(self.session, self.company, external_ids)

  async def row(self, external_id: str = ORDER_ID) -> dict[str, Any]:
    found = await self.session.execute(text("SELECT * FROM webshop_orders WHERE company_id = :c AND external_id = :e"), {"c": self.company, "e": external_id})
    return dict(found.mappings().one())

  async def ids(self) -> set[str]:
    return set((await self.session.execute(text("SELECT external_id FROM webshop_orders WHERE company_id = :c"), {"c": self.company})).scalars())


@pytest.fixture
def shop(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Shop:
  async def fetch_exchange_rate(currency: str, day: Any = None, session: Any = None) -> Any:
    return {"currency": currency, "rate": Decimal("11.5"), "date": day} if currency == "EUR" else None

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_exchange_rate)
  return Shop(session, company, user)


def counts(result: WebshopOrderUpsertResult) -> dict[str, int]:
  """The counters that are not zero."""
  names = ("inserted", "updated", "unchanged", "frozen_flagged", "cross_marked", "errors")
  return {name: getattr(result, name) for name in names if getattr(result, name)}


@pytest.mark.asyncio
class TestUpsertWebshopOrders:
  async def test_inserts_a_new_sek_order_with_resolved_fx_and_no_legacy_link(self, shop: Shop) -> None:
    assert counts(await shop.upsert(make_upsert())) == {"inserted": 1}
    stored = await shop.row()
    assert (stored["company_id"], stored["user_id"], str(stored["connection_id"])) == (shop.company, shop.user.id, CONNECTION)
    assert (stored["total_sek"], stored["exchange_rate"], stored["legacy_transaction_id"]) == (500, 1, None)
    assert (stored["order_date"], stored["vat_breakdown"]) == (date(2026, 8, 1), [{"rate": 25, "net": 400, "tax": 100}])

  async def test_no_rows_is_no_work(self, shop: Shop) -> None:
    assert await shop.upsert() == WebshopOrderUpsertResult()

  async def test_parents_a_refund_to_an_order_inserted_in_the_same_call(self, shop: Shop) -> None:
    assert counts(await shop.upsert(make_refund(), make_upsert())) == {"inserted": 2}
    refund = await shop.row(REFUND_ID)
    assert (refund["row_type"], refund["parent_order_id"]) == ("refund", (await shop.row())["id"])

  async def test_counts_an_already_linked_refund_as_unchanged(self, shop: Shop) -> None:
    await shop.upsert(make_upsert(), make_refund())
    assert counts(await shop.upsert(make_refund())) == {"unchanged": 1}

  async def test_links_a_refund_stored_before_its_order_once_the_order_is_found(self, shop: Shop) -> None:
    order = await shop.store()
    await shop.store(external_id=REFUND_ID, row_type="refund", total=Decimal(-500), total_tax=Decimal(-100), total_sek=Decimal(-500))
    assert counts(await shop.upsert(make_refund())) == {"updated": 1}
    assert (await shop.row(REFUND_ID))["parent_order_id"] == order
    # A later batch without the order keeps the link.
    await shop.session.execute(text("UPDATE webshop_orders SET external_id = 'renamed' WHERE id = :id"), {"id": order})
    assert counts(await shop.upsert(make_refund(status="refunded"))) == {"updated": 1}
    assert (await shop.row(REFUND_ID))["parent_order_id"] == order

  async def test_cross_marks_rows_whose_external_id_already_exists_in_the_transactions_feed(self, shop: Shop) -> None:
    transaction = await insert(
      shop.session,
      "transactions",
      company_id=shop.company,
      user_id=shop.user.id,
      date=date(2026, 8, 1),
      description="Order 1001",
      amount=Decimal(500),
      external_id=ORDER_ID,
    )
    assert counts(await shop.upsert(make_upsert())) == {"inserted": 1, "cross_marked": 1}
    assert (await shop.row())["legacy_transaction_id"] == transaction
    # An already stored row is linked too, once.
    await shop.session.execute(text("UPDATE webshop_orders SET legacy_transaction_id = NULL WHERE external_id = :e"), {"e": ORDER_ID})
    assert counts(await shop.upsert(make_upsert())) == {"updated": 1, "cross_marked": 1}
    assert counts(await shop.upsert(make_upsert())) == {"unchanged": 1}

  async def test_updates_an_unfrozen_existing_row_when_status_moves(self, shop: Shop) -> None:
    await shop.store()
    assert counts(await shop.upsert(make_upsert(status="completed"))) == {"updated": 1}
    assert (await shop.row())["status"] == "completed"

  async def test_refreshes_the_money_of_an_unfrozen_row(self, shop: Shop) -> None:
    await shop.store()
    vat = [{"rate": Decimal(25), "net": Decimal(480), "tax": Decimal(120)}]
    assert counts(await shop.upsert(make_upsert(total=Decimal(600), total_tax=Decimal(120), vat_breakdown=vat))) == {"updated": 1}
    stored = await shop.row()
    assert (stored["total"], stored["total_sek"], stored["vat_breakdown"]) == (600, 600, [{"rate": 25, "net": 480, "tax": 120}])

  async def test_counts_an_identical_re_poll_as_unchanged_without_writing(self, shop: Shop) -> None:
    order = await shop.store()
    before = await row(shop.session, "webshop_orders", order)
    assert counts(await shop.upsert(make_upsert())) == {"unchanged": 1}
    assert await row(shop.session, "webshop_orders", order) == before

  @pytest.mark.parametrize("frozen", [{}, MARKED])
  async def test_treats_reordered_jsonb_keys_and_fractional_amounts_as_unchanged(self, shop: Shop, frozen: dict[str, Any]) -> None:
    await shop.store(
      vat_breakdown=[{"net": 80.1, "tax": 19.9, "rate": 25}],
      line_items=[{"vat_rate": 25, "total_tax": 19.9, "total": 80.1, "quantity": 1, "name": "A"}],
      **frozen,
    )
    vat = [{"rate": Decimal(25), "net": Decimal("80.1"), "tax": Decimal("19.9")}]
    items = [{"name": "A", "quantity": Decimal(1), "total": Decimal("80.1"), "total_tax": Decimal("19.9"), "vat_rate": Decimal(25)}]
    assert counts(await shop.upsert(make_upsert(vat_breakdown=vat, line_items=items))) == {"unchanged": 1}

  async def test_a_corrected_line_item_is_stored(self, shop: Shop) -> None:
    item = {"name": "A", "quantity": 1, "total": 400, "total_tax": 100, "vat_rate": 25}
    await shop.store(line_items=[item])
    assert counts(await shop.upsert(make_upsert(line_items=[item | {"quantity": 2}]))) == {"updated": 1}
    assert (await shop.row())["line_items"][0]["quantity"] == 2

  async def test_flags_a_frozen_row_whose_financials_drifted_instead_of_updating_them(self, shop: Shop) -> None:
    await shop.store(**MARKED)
    changed = make_upsert(total=Decimal(600), status="completed", paid_date="2026-08-05", customer_name="Annan", line_items=[{"name": "A"}])
    assert counts(await shop.upsert(changed)) == {"updated": 1, "frozen_flagged": 1}
    stored = await shop.row()
    assert (stored["remote_changed_after_freeze"], stored["status"]) == (True, "completed")
    assert (stored["total"], stored["total_sek"], stored["paid_date"], stored["line_items"]) == (500, 500, date(2026, 8, 1), [])
    assert stored["customer_name"] == "Test Person"
    # Already flagged and nothing else new.
    assert counts(await shop.upsert(changed)) == {"unchanged": 1}

  async def test_each_kind_of_frozen_row_is_booked_invoiced_or_marked(self) -> None:
    open_row = {"journal_entry_id": None, "invoice_id": None, "manually_booked_at": None}
    assert ingest._is_frozen(open_row) is False
    for column in open_row:
      assert ingest._is_frozen(open_row | {column: "x"}) is True

  async def test_does_not_flag_a_booked_row_stored_on_the_utc_day(self, shop: Shop) -> None:
    # 2026-10-31T23:30Z is 00:30 on 1 November in Stockholm: the earlier sync stored 2026-10-31, the sync now reads 2026-11-01
    # from the same order.
    await shop.store(order_date=date(2026, 10, 31), paid_date=date(2026, 10, 31), **MARKED)
    assert counts(await shop.upsert(make_upsert(order_date="2026-11-01", paid_date="2026-11-01"))) == {"unchanged": 1}
    assert await shop.ids() == {ORDER_ID}

  async def test_still_flags_a_booked_row_whose_date_really_moved(self, shop: Shop) -> None:
    await shop.store(order_date=date(2026, 10, 30), paid_date=date(2026, 10, 30), **MARKED)
    assert counts(await shop.upsert(make_upsert(order_date="2026-11-01", paid_date="2026-11-01"))) == {"updated": 1, "frozen_flagged": 1}
    stored = await shop.row()
    assert (stored["remote_changed_after_freeze"], stored["order_date"]) == (True, date(2026, 10, 30))

  async def test_moves_an_unbooked_row_onto_the_swedish_day_in_place(self, shop: Shop) -> None:
    await shop.store(order_date=date(2026, 10, 31), paid_date=date(2026, 10, 31))
    assert counts(await shop.upsert(make_upsert(order_date="2026-11-01", paid_date="2026-11-01"))) == {"updated": 1}
    stored = await shop.row()
    assert (stored["order_date"], stored["paid_date"]) == (date(2026, 11, 1), date(2026, 11, 1))
    assert await shop.ids() == {ORDER_ID}

  async def test_fills_in_the_country_on_a_booked_row_that_has_none(self, shop: Shop) -> None:
    await shop.store(customer_country=None, **MARKED)
    assert counts(await shop.upsert(make_upsert(customer_country="DK"))) == {"updated": 1}
    stored = await shop.row()
    assert (stored["customer_country"], stored["remote_changed_after_freeze"]) == ("DK", False)

  async def test_never_changes_the_country_a_booked_row_already_has(self, shop: Shop) -> None:
    await shop.store(customer_country="DK", **MARKED)
    assert counts(await shop.upsert(make_upsert(customer_country="DE"))) == {"unchanged": 1}
    assert (await shop.row())["customer_country"] == "DK"

  async def test_never_clears_the_country_of_a_booked_row_when_the_store_withholds_it(self, shop: Shop) -> None:
    await shop.store(customer_country="NO", **MARKED)
    assert counts(await shop.upsert(make_upsert(customer_country=None, status="completed"))) == {"updated": 1}
    stored = await shop.row()
    assert (stored["status"], stored["customer_country"]) == ("completed", "NO")

  async def test_leaves_total_sek_empty_when_the_exchange_rate_cannot_resolve(self, shop: Shop) -> None:
    await shop.upsert(make_upsert(currency="ISK", total=Decimal(900)))
    stored = await shop.row()
    assert (stored["total_sek"], stored["exchange_rate"]) == (None, None)

  async def test_a_failed_rate_fetch_leaves_the_row_unbookable_until_a_later_sync(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_args: Any) -> Any:
      raise RuntimeError("Riksbanken svarar inte")

    euro = make_upsert(currency="EUR", total=Decimal(100), total_tax=Decimal(20))
    with monkeypatch.context() as patched:
      patched.setattr(riksbanken, "fetch_exchange_rate", down)
      assert counts(await shop.upsert(euro)) == {"inserted": 1}
    assert (await shop.row())["total_sek"] is None
    assert counts(await shop.upsert(euro)) == {"updated": 1}
    assert (await shop.row())["total_sek"] == 1150

  async def test_converts_non_sek_totals_with_the_fetched_rate(self, shop: Shop) -> None:
    await shop.upsert(make_upsert(currency="eur", total=Decimal(100), total_tax=Decimal(20)))
    stored = await shop.row()
    assert (stored["currency"], stored["total_sek"], stored["exchange_rate"]) == ("EUR", 1150, Decimal("11.5"))

  @pytest.mark.parametrize(("paid_date", "rate_day"), [("2026-08-03", "2026-08-03"), (None, "2026-08-01")])
  async def test_the_rate_is_the_paid_days_else_the_order_days(self, shop: Shop, monkeypatch: pytest.MonkeyPatch, paid_date: str | None, rate_day: str) -> None:
    days: list[str] = []

    async def fetch(currency: str, day: Any = None, session: Any = None) -> Any:
      days.append(str(day)[:10])
      return {"currency": currency, "rate": Decimal("11.5"), "date": day}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)
    await shop.upsert(make_upsert(currency="EUR", paid_date=paid_date))
    assert days == [rate_day]

  async def test_heals_an_unbooked_row_stored_with_a_currency_symbol_once_the_sync_sends_the_code(self, shop: Shop) -> None:
    # A store plugin wrote the HTML-encoded SEK symbol into the order currency; the row landed with that string and no SEK amount.
    await shop.store(currency="&#107;&#114;", total_sek=None, exchange_rate=None)
    assert counts(await shop.upsert(make_upsert())) == {"updated": 1}
    stored = await shop.row()
    assert (stored["currency"], stored["total_sek"], stored["exchange_rate"]) == ("SEK", 500, 1)

  async def test_never_rewrites_the_currency_of_a_booked_row_stored_with_a_currency_symbol(self, shop: Shop) -> None:
    await shop.store(currency="&#107;&#114;", **MARKED)
    assert counts(await shop.upsert(make_upsert())) == {"updated": 1, "frozen_flagged": 1}
    stored = await shop.row()
    assert (stored["remote_changed_after_freeze"], stored["currency"]) == (True, "&#107;&#114;")

  async def test_surfaces_a_failed_read_without_raising(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "_EXISTING_COLUMNS", "no_such_column")
    result = await shop.upsert(make_upsert())
    assert counts(result) == {"errors": 1}
    assert result.first_error is not None
    assert result.first_error["code"] == "42703"
    assert "no_such_column" in result.first_error["message"]
    assert await shop.ids() == set()

  async def test_a_refused_insert_batch_is_one_error_and_the_other_batches_land(self, shop: Shop) -> None:
    result = await shop.upsert(make_upsert(platform="etsy"), make_refund())
    assert counts(result) == {"inserted": 1, "errors": 1}
    assert result.first_error is not None
    assert result.first_error["code"] == "23514"
    assert await shop.ids() == {REFUND_ID}

  async def test_writes_only_the_companys_own_row(self, shop: Shop) -> None:
    other = await make_company(shop.session, shop.user, name="Annan AB", active=False)
    theirs = await insert_order(shop.session, other, shop.user, external_id=ORDER_ID)
    assert counts(await shop.upsert(make_upsert(status="completed"))) == {"inserted": 1}
    assert (await row(shop.session, "webshop_orders", theirs))["status"] == "processing"


@pytest.mark.asyncio
class TestShipsNothing:
  async def test_stores_it_on_insert_false_when_the_platform_does_not_send_it(self, shop: Shop) -> None:
    await shop.upsert(make_upsert(external_id="a", ships_nothing=True), make_upsert(external_id="b"))
    assert [(await shop.row(e))["ships_nothing"] for e in ("a", "b")] == [True, False]

  async def test_updates_an_unbooked_row_whose_reading_changed_and_nothing_else(self, shop: Shop) -> None:
    await shop.store()
    assert counts(await shop.upsert(make_upsert(ships_nothing=True))) == {"updated": 1}
    assert (await shop.row())["ships_nothing"] is True

  async def test_counts_a_row_as_unchanged_when_something_ships(self, shop: Shop) -> None:
    await shop.store()
    assert counts(await shop.upsert(make_upsert(ships_nothing=False))) == {"unchanged": 1}

  async def test_leaves_a_booked_row_alone(self, shop: Shop) -> None:
    await shop.store(**MARKED)
    assert counts(await shop.upsert(make_upsert(ships_nothing=True))) == {"unchanged": 1}
    assert (await shop.row())["ships_nothing"] is False


@pytest.mark.asyncio
class TestBillingAddress:
  ADDRESS = {
    "customer_address_line1": "Storgatan 1",
    "customer_address_line2": "Lgh 1102",
    "customer_postal_code": "111 22",
    "customer_city": "Stockholm",
  }

  async def address(self, shop: Shop, external_id: str = ORDER_ID) -> dict[str, Any]:
    stored = await shop.row(external_id)
    return {column: stored[column] for column in self.ADDRESS}

  async def test_stores_it_on_insert_null_when_the_platform_does_not_send_it(self, shop: Shop) -> None:
    await shop.upsert(make_upsert(external_id="a", **self.ADDRESS), make_upsert(external_id="b"))
    assert await self.address(shop, "a") == self.ADDRESS
    assert await self.address(shop, "b") == dict.fromkeys(self.ADDRESS)

  async def test_fills_it_in_on_an_unbooked_row_synced_before_the_store_sent_it(self, shop: Shop) -> None:
    await shop.store()
    assert counts(await shop.upsert(make_upsert(**self.ADDRESS))) == {"updated": 1}
    assert await self.address(shop) == self.ADDRESS

  async def test_refreshes_a_corrected_address_on_an_unbooked_row(self, shop: Shop) -> None:
    await shop.store(**self.ADDRESS)
    corrected = self.ADDRESS | {"customer_address_line1": "Storgatan 3"}
    assert counts(await shop.upsert(make_upsert(**corrected))) == {"updated": 1}
    assert await self.address(shop) == corrected

  async def test_counts_the_same_address_as_unchanged(self, shop: Shop) -> None:
    await shop.store(**self.ADDRESS)
    assert counts(await shop.upsert(make_upsert(**self.ADDRESS))) == {"unchanged": 1}

  async def test_leaves_a_booked_row_alone_like_the_other_customer_fields(self, shop: Shop) -> None:
    await shop.store(**MARKED)
    assert counts(await shop.upsert(make_upsert(**self.ADDRESS))) == {"unchanged": 1}
    assert await self.address(shop) == dict.fromkeys(self.ADDRESS)


@pytest.mark.asyncio
class TestRemoveWebshopOrders:
  async def failed(self, shop: Shop, external_id: str = ORDER_ID, **overrides: Any) -> UUID:
    """A checkout the store reports as failed."""
    return await shop.store(**({"external_id": external_id, "status": "failed", "is_paid": False, "paid_date": None} | overrides))

  async def test_deletes_unfrozen_rows_and_reports_the_count(self, shop: Shop) -> None:
    await self.failed(shop)
    await self.failed(shop, SECOND_ID)
    await self.failed(shop, "not asked for")
    assert await shop.remove(ORDER_ID, SECOND_ID) == WebshopOrderRemovalResult(removed=2)
    assert await shop.ids() == {"not asked for"}

  @pytest.mark.parametrize("kept", [MARKED, {"is_paid": True}])
  async def test_does_nothing_when_no_unfrozen_row_matches(self, shop: Shop, kept: dict[str, Any]) -> None:
    await self.failed(shop, **kept)
    assert await shop.remove(ORDER_ID) == WebshopOrderRemovalResult()
    assert await shop.ids() == {ORDER_ID}

  async def test_the_delete_repeats_every_guard_of_the_candidate_select(self) -> None:
    # A row frozen between the two round trips must survive.
    for guard in ("is_paid = false", "journal_entry_id IS NULL", "invoice_id IS NULL", "manually_booked_at IS NULL", "legacy_transaction_id IS NULL"):
      assert guard in ingest._REMOVABLE

  async def test_a_row_frozen_between_the_select_and_the_delete_survives(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    order = await self.failed(shop)
    attempt = ingest.attempt

    async def booked_meanwhile(session: AsyncSession, statement: Any, params: Any = None) -> Any:
      if "DELETE" in statement:
        await session.execute(text("UPDATE webshop_orders SET manually_booked_at = now() WHERE id = :id"), {"id": order})
      return await attempt(session, statement, params)

    monkeypatch.setattr(ingest, "attempt", booked_meanwhile)
    assert await shop.remove(ORDER_ID) == WebshopOrderRemovalResult()
    assert await shop.ids() == {ORDER_ID}

  async def test_spares_a_parent_whose_refund_child_is_frozen(self, shop: Shop) -> None:
    parent = await self.failed(shop)
    await self.failed(shop, SECOND_ID)
    await shop.store(external_id=REFUND_ID, row_type="refund", parent_order_id=parent, **MARKED)
    assert await shop.remove(ORDER_ID, SECOND_ID) == WebshopOrderRemovalResult(removed=1)
    assert await shop.ids() == {ORDER_ID, REFUND_ID}

  async def test_surfaces_delete_errors_without_raising(self, shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.failed(shop)
    attempt = ingest.attempt

    async def refused(session: AsyncSession, statement: str, params: Any = None) -> Any:
      return await attempt(session, statement.replace("DELETE FROM webshop_orders", "DELETE FROM no_such_table"), params)

    monkeypatch.setattr(ingest, "attempt", refused)
    result = await shop.remove(ORDER_ID)
    assert (result.removed, result.errors) == (0, 1)
    assert result.first_error is not None
    assert "no_such_table" in result.first_error["message"]

  async def test_returns_immediately_on_an_empty_id_list(self, shop: Shop) -> None:
    assert await shop.remove() == WebshopOrderRemovalResult()
