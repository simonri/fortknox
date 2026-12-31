"""Ports of src/extensions/general/zettle/__tests__/order-sync.test.ts, order-sync-claim.test.ts, credentials.test.ts and
oauth.test.ts, and the run itself: the connection is a real row and the purchases land in webshop_orders. Zettle's token and purchase
endpoints are the doubles, and the ingest where a case needs it to fail."""

import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import pytest
from api.accounts.ops import DbResult
from api.bookkeeping.rows import pg_row
from api.models.user import User
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.webshops.conftest import APP, insert, row
from api.transactions.feed_sync import parse_backfill_from
from api.webshop_orders import ingest
from api.webshop_orders.types import WebshopOrderUpsert, WebshopOrderUpsertResult
from api.zettle import api_client, oauth, order_sync
from api.zettle.api_client import PurchasesPage, ZettleApiError
from api.zettle.credentials import decrypt_credential, encrypt_credential, is_zettle_configured, refresh_token_of
from api.zettle.oauth import ZETTLE_OAUTH_SCOPES, ZettleOAuthError, ZettleTokenPair, build_authorize_url
from api.zettle.order_sync import (
  build_vat_breakdown,
  from_minor,
  map_line_items,
  map_purchase_to_webshop_rows,
  purchase_qualifies_as_paid_sale,
  purchase_qualifies_as_refund,
  resolve_window_start_iso,
  sync_zettle_purchases,
  unsupported_reason,
  zettle_purchase_external_id,
  zettle_store_scope,
)
from api.zettle.repository import ZettleRepository
from api.zettle.types import MAX_BACKFILL_YEARS, ZettlePurchase
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

SALE = "11111111-1111-1111-1111-111111111111"
REFUND = "22222222-2222-2222-2222-222222222222"
CONNECTION = {"id": "conn-1", "organization_name": "Caféet"}
CONNECTED = datetime(2026, 8, 31, tzinfo=UTC)
SOLD = datetime(2026, 9, 1, 12, tzinfo=UTC)
FREE = datetime(1970, 1, 1, tzinfo=UTC)
TABLE = "zettle_connections"


def product(**overrides: Any) -> dict[str, Any]:
  return {"quantity": "1", "type": "PRODUCT", "name": "Kaffe", "vatPercentage": 25, "rowTaxableAmount": 10000, **overrides}


def sale(**overrides: Any) -> ZettlePurchase:
  purchase: Any = {
    "purchaseUUID1": SALE,
    "purchaseNumber": 42,
    "globalPurchaseNumber": 42,
    "amount": 12500,
    "vatAmount": 2500,
    "currency": "SEK",
    "country": "SE",
    "created": "2026-09-01T12:00:00.000+0000",
    "refund": False,
    "products": [product()],
    "payments": [{"type": "IZETTLE_CARD", "uuid": "pay-1", "amount": 12500}],
    "groupedVatAmounts": {"25.0": 2500},
    **overrides,
  }
  return purchase


def refund(**overrides: Any) -> ZettlePurchase:
  values = {
    "purchaseUUID1": REFUND,
    "refund": True,
    "amount": -12500,
    "vatAmount": -2500,
    "refundsPurchaseUUID1": SALE,
    "products": [product(quantity="-1", rowTaxableAmount=-10000)],
    "groupedVatAmounts": {"25.0": -2500},
  }
  return sale(**values | overrides)


def mapped(purchase: ZettlePurchase) -> list[WebshopOrderUpsert]:
  return map_purchase_to_webshop_rows(CONNECTION, "org-1", purchase)


@pytest.fixture(autouse=True)
def _configured(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "ZETTLE_CLIENT_ID", "client-123")
  monkeypatch.setattr(settings, "ZETTLE_CLIENT_SECRET", "secret-456")
  monkeypatch.setattr(settings, "ZETTLE_CREDENTIALS_ENCRYPTION_KEY", "test-key")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)


class TestCredentials:
  def test_round_trips_the_ciphertext(self) -> None:
    cipher = encrypt_credential("IZSEC-refresh-token")
    assert "IZSEC" not in cipher
    assert decrypt_credential(cipher) == "IZSEC-refresh-token"

  @pytest.mark.parametrize("missing", ["ZETTLE_CLIENT_ID", "ZETTLE_CLIENT_SECRET", "ZETTLE_CREDENTIALS_ENCRYPTION_KEY"])
  def test_is_configured_only_when_all_three_settings_are_set(self, missing: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_zettle_configured() is True
    monkeypatch.setattr(settings, missing, "")
    assert is_zettle_configured() is False


def test_builds_the_authorize_url_with_purchase_and_userinfo_scopes() -> None:
  url = urlsplit(build_authorize_url("state-abc"))
  assert f"{url.scheme}://{url.netloc}{url.path}" == "https://oauth.zettle.com/authorize"
  # The registered redirect is the web app's hop page.
  assert dict(parse_qsl(url.query)) == {
    "response_type": "code",
    "client_id": "client-123",
    "state": "state-abc",
    "scope": ZETTLE_OAUTH_SCOPES,
    "redirect_uri": f"{APP}/extensions/zettle/callback",
  }
  assert ZETTLE_OAUTH_SCOPES.split() == ["READ:PURCHASE", "READ:USERINFO"]


class TestMapping:
  def test_a_service_charge_splits_as_every_other_gross_amount_does_vat_first(self) -> None:
    # 1,26 kr at 12 % holds 0,135 kr of VAT: 0,14 kr VAT, 1,12 kr net.
    [line] = map_line_items(self.charge(126, 12))
    assert (line["name"], line["total"], line["total_tax"], line["vat_rate"]) == ("Serviceavgift", Decimal("1.12"), Decimal("0.14"), 12)

  def test_a_service_charge_keeps_its_whole_gross_at_no_rate(self) -> None:
    [line] = map_line_items(self.charge(126, 0))
    assert (line["total"], line["total_tax"], line["vat_rate"]) == (Decimal("1.26"), 0, 0)

  @staticmethod
  def charge(gross_minor: int, rate: int) -> ZettlePurchase:
    charge = {"title": "Serviceavgift", "amount": gross_minor, "vatPercentage": rate, "quantity": "1"}
    return sale(amount=gross_minor, products=[], groupedVatAmounts={}, serviceCharge=charge)

  def test_a_product_rows_vat_is_the_exact_vat_on_its_net(self) -> None:
    # 2,75 kr at 6 % is 0,17 kr.
    [line] = map_line_items(sale(amount=292, products=[product(name="Bok", rowTaxableAmount=275, vatPercentage=6)]))
    assert (line["total"], line["total_tax"]) == (Decimal("2.75"), Decimal("0.17"))

  def test_the_external_id_template_is_frozen(self) -> None:
    assert zettle_store_scope("org-abc") == "org-abc"
    assert zettle_purchase_external_id("org-abc", "p-1") == "zettle_org-abc_purchase_p-1"

  def test_qualifies_card_sales_and_rejects_invoice_only_purchases(self) -> None:
    assert purchase_qualifies_as_paid_sale(sale())
    assert not purchase_qualifies_as_paid_sale(sale(payments=[{"type": "IZETTLE_INVOICE", "amount": 12500}]))
    assert not purchase_qualifies_as_paid_sale(sale(amount=0))

  def test_qualifies_refunds_by_the_refund_flag(self) -> None:
    assert purchase_qualifies_as_refund(refund())

  def test_builds_the_vat_breakdown_from_grouped_vat_amounts(self) -> None:
    assert build_vat_breakdown(sale()) == [{"rate": 25, "net": 100, "tax": 25}]

  def test_maps_line_items_that_reconstruct_the_charged_total(self) -> None:
    assert map_line_items(sale()) == [{"name": "Kaffe", "quantity": 1, "total": 100, "total_tax": 25, "vat_rate": 25}]

  def test_maps_a_paid_sale_into_a_webshop_order_row_with_underlag(self) -> None:
    [order] = mapped(sale())
    assert order["external_id"] == f"zettle_org-1_purchase_{SALE}"
    assert (order["platform"], order["row_type"], order["is_paid"], order["status"], order["order_number"]) == ("zettle", "order", True, "paid", "42")
    assert (order["total"], order["total_tax"], order["payment_method"], order["payment_method_title"]) == (125, 25, "IZETTLE_CARD", "Kort")
    assert len(order["line_items"]) == 1
    assert order["vat_breakdown"] == [{"rate": 25, "net": 100, "tax": 25}]

  def test_maps_a_refund_with_its_parents_external_id(self) -> None:
    [row_] = mapped(refund())
    assert (row_["row_type"], row_["total"], row_["parent_external_id"]) == ("refund", -125, f"zettle_org-1_purchase_{SALE}")

  def test_keeps_line_items_and_row_derived_net_when_zettles_rounding_drifts_one_ore_per_row(self) -> None:
    # 33.37 kr at 25%: Zettle net 26.70, re-derived tax 6.68, row sum 33.38.
    rows = [product(name="Bulle", rowTaxableAmount=2670)]
    drifted = sale(amount=3337, vatAmount=667, products=rows, groupedVatAmounts={"25.0": 667})
    assert len(map_line_items(drifted)) == 1
    # Net comes from the row (26.70), not tax / rate (26.68).
    assert build_vat_breakdown(drifted) == [{"rate": 25, "net": Decimal("26.7"), "tax": Decimal("6.67")}]
    # Two öre off on a single row is not rounding: drop the snapshot.
    assert map_line_items(sale(amount=3340, products=rows)) == []

  def test_falls_back_to_tax_over_rate_when_rows_carry_no_net(self) -> None:
    assert build_vat_breakdown(sale(products=[])) == [{"rate": 25, "net": 100, "tax": 25}]

  def test_imports_sales_the_row_model_cannot_book_as_unpaid_needs_review_rows(self) -> None:
    [split] = mapped(sale(payments=[{"type": "IZETTLE_CARD", "uuid": "p1", "amount": 7500}, {"type": "IZETTLE_CASH", "uuid": "p2", "amount": 5000}]))
    assert (split["is_paid"], split["status"], split["payment_method_title"]) == (False, "needs_review", "Delad betalning: bokför manuellt")
    # Card + unpaid invoice split must not count as paid either.
    assert unsupported_reason(sale(payments=[{"type": "IZETTLE_CARD", "amount": 5000}, {"type": "IZETTLE_INVOICE", "amount": 7500}])) == "split_tender"
    assert unsupported_reason(sale(payments=[{"type": "GIFTCARD", "amount": 12500}])) == "voucher_tender"
    assert unsupported_reason(sale(products=[product(type="GIFTCARD", name="Presentkort", vatPercentage=0, rowTaxableAmount=12500)])) == "giftcard_sale"
    assert unsupported_reason(sale(payments=[{"type": "IZETTLE_CARD", "amount": 12500, "gratuityAmount": 1000}])) == "gratuity"
    # Two card payments go to the same account: still one tender.
    assert unsupported_reason(sale(payments=[{"type": "IZETTLE_CARD", "amount": 6000}, {"type": "IZETTLE_CARD", "amount": 6500}])) is None
    assert unsupported_reason(sale()) is None

  def test_does_not_import_a_refund_of_an_unsupported_sale(self) -> None:
    assert mapped(refund(payments=[{"type": "GIFTCARD", "amount": -12500}])) == []

  def test_converts_minor_units(self) -> None:
    assert (from_minor(12500), from_minor(-50)) == (125, -0.5)

  @pytest.mark.parametrize(
    ("created", "day"),
    [
      # Winter time: 23:30 UTC on 31 October is 00:30 on 1 November in Stockholm.
      ("2026-10-31T23:30:00.000+0000", "2026-11-01"),
      # Summer time: 22:30 UTC on 31 August is 00:30 on 1 September.
      ("2026-08-31T22:30:00.000Z", "2026-09-01"),
      # 21:30 UTC is still 23:30 on 31 August there.
      ("2026-08-31T21:30:00.000+0000", "2026-08-31"),
    ],
  )
  def test_dates_a_purchase_on_the_swedish_day_not_the_utc_day(self, created: str, day: str) -> None:
    [order] = mapped(sale(created=created))
    assert (order["order_date"], order["paid_date"]) == (day, day)


class TestSyncWindow:
  CONNECTED_AT = "2026-09-09T10:00:00.000Z"

  def start(self, **overrides: Any) -> str:
    seeded = {"connected_at": self.CONNECTED_AT, "created_at": "2026-09-09T09:59:00.000Z", "last_order_synced_at": self.CONNECTED_AT}
    return resolve_window_start_iso(seeded | overrides)

  def test_starts_the_first_sync_at_the_connection_moment_not_a_day_earlier(self) -> None:
    # The callback seeds the cursor with connected_at; the 24 h overlap must not drag the window back into sales the user booked from
    # the bank.
    assert self.start() == self.CONNECTED_AT

  def test_keeps_the_24h_overlap_once_the_cursor_has_moved_past_the_connection(self) -> None:
    assert self.start(last_order_synced_at="2026-09-20T10:00:00.000Z") == "2026-09-19T10:00:00.000Z"

  def test_clamps_the_overlap_at_the_connection_moment_while_it_is_still_within_a_day(self) -> None:
    assert self.start(last_order_synced_at="2026-09-09T18:00:00.000Z") == self.CONNECTED_AT

  def test_falls_back_to_the_connections_own_start_when_the_cursor_is_null(self) -> None:
    assert self.start(last_order_synced_at=None) == self.CONNECTED_AT
    assert self.start(last_order_synced_at=None, connected_at=None) == "2026-09-09T09:59:00.000Z"

  def test_honours_an_explicit_backfill_cursor_exactly(self) -> None:
    assert self.start(last_order_synced_at="2026-01-01T00:00:00.000Z") == "2026-01-01T00:00:00.000Z"


class TestParseBackfillFrom:
  """Zettle's backfill bound through the shared parser."""

  NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)

  def parse(self, value: object) -> dict[str, str]:
    return parse_backfill_from(value, MAX_BACKFILL_YEARS, self.NOW)

  def test_accepts_a_plain_date_and_pins_it_to_midnight_utc(self) -> None:
    assert self.parse("2026-01-01") == {"iso": "2026-01-01T00:00:00.000Z"}

  @pytest.mark.parametrize("value", [None, "2026-1-1", 20260101])
  def test_rejects_anything_that_is_not_a_yyyy_mm_dd_string(self, value: object) -> None:
    assert self.parse(value) == {"error": "invalid"}

  def test_rejects_a_day_that_does_not_exist_instead_of_rolling_it_over(self) -> None:
    assert self.parse("2026-02-31") == {"error": "invalid"}

  def test_rejects_a_future_start_date(self) -> None:
    assert self.parse("2026-09-15") == {"error": "future"}

  def test_caps_how_far_back_a_backfill_may_reach(self) -> None:
    assert self.parse("2023-09-15") == {"iso": "2023-09-15T00:00:00.000Z"}
    assert self.parse("2023-09-12") == {"error": "too_old"}


class Zettle:
  """The connected organisation: its token endpoint and its purchase pages, answered in order (then empty ones)."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.monkeypatch = monkeypatch
    self.refresh = AsyncSpy(ZettleTokenPair(access_token="access-1", refresh_token="refresh-2", expires_in=7200))
    self.pages: list[PurchasesPage | Exception] = []
    self.asked: list[tuple[str, str, str | None]] = []
    """(access token, startDate, lastPurchaseHash) of every page call."""
    self.locks: list[datetime] = []
    """The stored claim at every page call."""

    async def list_purchases_page(access_token: str, *, start_date: str, last_purchase_hash: str | None) -> PurchasesPage:
      self.asked.append((access_token, start_date, last_purchase_hash))
      self.locks.append((await self.stored())["sync_lock_until"])
      answer = self.pages.pop(0) if self.pages else self.page()
      if isinstance(answer, Exception):
        raise answer
      return answer

    monkeypatch.setattr(oauth, "refresh_access_token", self.refresh)
    monkeypatch.setattr(api_client, "list_purchases_page", list_purchases_page)

  @staticmethod
  def page(*purchases: ZettlePurchase, more: str | None = None) -> PurchasesPage:
    return PurchasesPage(purchases=list(purchases), last_purchase_hash=more, has_more=more is not None)

  async def connect(self, **columns: Any) -> dict[str, Any]:
    values = {
      "company_id": self.company,
      "user_id": self.user.id,
      "status": "active",
      "organization_uuid": "org-1",
      "organization_name": "Caféet",
      "refresh_token_encrypted": encrypt_credential("refresh-1"),
      "error_message": "Senaste felet",
      "connected_at": CONNECTED,
      "last_order_synced_at": CONNECTED,
      **columns,
    }
    return pg_row(await row(self.session, TABLE, await insert(self.session, TABLE, **values)))

  async def stored(self) -> dict[str, Any]:
    return dict((await self.session.execute(text(f"SELECT * FROM {TABLE} WHERE company_id = :c"), {"c": self.company})).mappings().one())

  async def orders(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM webshop_orders WHERE company_id = :c ORDER BY external_id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  def fail_update_of(self, column: str) -> None:
    """The database refuses the updates that write `column`."""
    update = ZettleRepository.update_connection

    async def refused(repository: ZettleRepository, connection_id: str, **columns: Any) -> DbResult:
      if column in columns:
        return DbResult([], DBAPIError("UPDATE", None, Exception("boom")))
      return await update(repository, connection_id, **columns)

    self.monkeypatch.setattr(ZettleRepository, "update_connection", refused)


@pytest.fixture
def zettle(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Zettle:
  return Zettle(session, company, user, monkeypatch)


def is_now(moment: datetime) -> bool:
  return abs(datetime.now(UTC) - moment) < timedelta(minutes=1)


@pytest.mark.asyncio
class TestSyncZettlePurchases:
  async def test_does_not_touch_the_rotating_refresh_token_when_another_run_holds_the_claim(self, zettle: Zettle) -> None:
    held = datetime.now(UTC) + timedelta(minutes=5)
    summary = await sync_zettle_purchases(zettle.session, await zettle.connect(sync_lock_until=held))
    assert summary.to_wire()["locked"] is True
    assert (zettle.refresh.calls, zettle.asked) == ([], [])
    # The other run's claim is not released.
    assert (await zettle.stored())["sync_lock_until"] == held

  async def test_an_expired_claim_is_taken_over_and_released_when_the_run_ends(self, zettle: Zettle) -> None:
    await sync_zettle_purchases(zettle.session, await zettle.connect(sync_lock_until=datetime.now(UTC) - timedelta(seconds=1)))
    [held] = zettle.locks
    assert timedelta(minutes=5) < held - datetime.now(UTC) <= timedelta(minutes=6)
    assert (await zettle.stored())["sync_lock_until"] == FREE

  async def test_a_refused_claim_fails_the_run(self, zettle: Zettle, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ZettleRepository, "claim_sync", AsyncSpy(DbResult([], DBAPIError("UPDATE", None, Exception("boom")))))
    with pytest.raises(RuntimeError, match="Failed to claim Zettle connection for sync"):
      await sync_zettle_purchases(zettle.session, await zettle.connect())
    assert zettle.refresh.calls == []

  @pytest.mark.parametrize("overrides", [{"status": "revoked"}, {"refresh_token_encrypted": None}, {"organization_uuid": None}])
  async def test_does_nothing_for_a_connection_without_credentials_or_not_active(self, zettle: Zettle, overrides: dict[str, Any]) -> None:
    summary = await sync_zettle_purchases(zettle.session, {**await zettle.connect(), **overrides})
    assert (summary.fetched, summary.locked, zettle.refresh.calls) == (0, False, [])

  async def test_imports_the_window_page_by_page_and_moves_the_cursor_to_the_run_start(self, zettle: Zettle) -> None:
    review = sale(purchaseUUID1="p-3", payments=[{"type": "GIFTCARD", "amount": 12500}])
    lost = refund(purchaseUUID1="p-4", payments=[{"type": "GIFTCARD", "amount": -12500}])
    zettle.pages = [zettle.page(sale(), review, more="h-1"), zettle.page(refund(), lost)]
    connection = await zettle.connect()
    summary = await sync_zettle_purchases(zettle.session, connection)
    assert zettle.asked == [("access-1", "2026-08-31T00:00:00.000Z", None), ("access-1", "2026-08-31T00:00:00.000Z", "h-1")]
    assert summary.to_wire() == {
      "fetched": 4, "refundsFetched": 2, "inserted": 3, "updated": 0, "unchanged": 0, "frozenFlagged": 0, "crossMarked": 0, "errors": 0,
      "needsReview": 1, "skippedUnsupported": 1,
    }  # fmt: skip
    sold, returned, unbookable = await zettle.orders()
    assert (sold["external_id"], sold["total"], sold["order_date"].isoformat(), sold["store_scope"]) == (
      f"zettle_org-1_purchase_{SALE}",
      125,
      "2026-09-01",
      "org-1",
    )
    assert (returned["total"], returned["parent_order_id"]) == (-125, sold["id"])
    assert (unbookable["is_paid"], unbookable["status"]) == (False, "needs_review")
    stored = await zettle.stored()
    assert is_now(stored["last_order_synced_at"])
    assert (stored["status"], stored["error_message"]) == ("active", None)
    # Zettle has killed the token this run started with.
    assert (zettle.refresh.last, refresh_token_of(stored)) == (("refresh-1",), "refresh-2")
    assert refresh_token_of(connection) == "refresh-2"

  async def test_a_second_run_of_the_same_window_changes_nothing(self, zettle: Zettle) -> None:
    connection = await zettle.connect()
    zettle.pages = [zettle.page(sale()), zettle.page(sale())]
    await sync_zettle_purchases(zettle.session, connection)
    summary = await sync_zettle_purchases(zettle.session, connection)
    assert (summary.inserted, summary.unchanged, len(await zettle.orders())) == (0, 1, 1)

  async def test_an_empty_window_moves_the_cursor_to_the_run_start(self, zettle: Zettle) -> None:
    summary = await sync_zettle_purchases(zettle.session, await zettle.connect())
    assert summary.fetched == 0
    assert is_now((await zettle.stored())["last_order_synced_at"])

  async def test_stops_the_run_when_the_rotated_token_cannot_be_stored(self, zettle: Zettle) -> None:
    zettle.fail_update_of("refresh_token_encrypted")
    with pytest.raises(RuntimeError, match="Failed to persist rotated Zettle refresh token"):
      await sync_zettle_purchases(zettle.session, await zettle.connect())
    assert zettle.asked == []
    assert (await zettle.stored())["sync_lock_until"] == FREE

  async def test_rows_that_could_not_be_written_hold_the_cursor_below_their_page(self, zettle: Zettle) -> None:
    zettle.monkeypatch.setattr(ingest, "upsert_webshop_orders", AsyncSpy(WebshopOrderUpsertResult(inserted=1, errors=1)))
    zettle.pages = [zettle.page(sale(created="2026-09-01T13:00:00.000+0000"), sale())]
    summary = await sync_zettle_purchases(zettle.session, await zettle.connect())
    assert summary.errors == 1
    assert (await zettle.stored())["last_order_synced_at"] == SOLD - timedelta(seconds=1)

  async def test_stops_before_fetching_when_the_deadline_is_reached(self, zettle: Zettle) -> None:
    summary = await sync_zettle_purchases(zettle.session, await zettle.connect(), None, time.time() * 1000 - 1)
    assert summary.to_wire()["deadlineReached"] is True
    assert zettle.asked == []
    assert (await zettle.stored())["last_order_synced_at"] == CONNECTED

  async def test_the_purchase_cap_leaves_the_rest_for_the_next_run(self, zettle: Zettle) -> None:
    zettle.monkeypatch.setattr(order_sync, "_MAX_PURCHASES_PER_RUN", 1)
    zettle.pages = [zettle.page(sale(), more="h-1"), zettle.page(refund())]
    summary = await sync_zettle_purchases(zettle.session, await zettle.connect())
    assert (summary.fetched, len(zettle.asked)) == (1, 1)
    assert (await zettle.stored())["last_order_synced_at"] == SOLD

  @pytest.mark.parametrize("error", [ZettleOAuthError("invalid_grant", 400), ZettleApiError("Zettle API 401", 401)], ids=["token", "purchases"])
  async def test_flips_the_connection_to_revoked_when_zettle_rejects_it(self, zettle: Zettle, error: Exception) -> None:
    if isinstance(error, ZettleOAuthError):
      zettle.refresh.answer = error
    else:
      zettle.pages = [error]
    summary = await sync_zettle_purchases(zettle.session, await zettle.connect(oauth_state="s-1"))
    assert summary.to_wire()["revoked"] is True
    stored = await zettle.stored()
    assert (stored["status"], stored["refresh_token_encrypted"], stored["oauth_state"]) == ("revoked", None, None)
    assert stored["error_message"] == "Zettle avvisade anslutningen. Anslut kontot igen."
    assert is_now(stored["disconnected_at"])
    assert stored["sync_lock_until"] == FREE

  async def test_another_failure_is_raised_with_the_processed_pages_kept_and_the_claim_released(self, zettle: Zettle) -> None:
    zettle.pages = [zettle.page(sale(), more="h-1"), ZettleApiError("Zettle API 500", 500)]
    with pytest.raises(ZettleApiError, match=re.escape("Zettle API 500")):
      await sync_zettle_purchases(zettle.session, await zettle.connect())
    stored = await zettle.stored()
    assert (stored["status"], stored["last_order_synced_at"], stored["sync_lock_until"]) == ("active", SOLD, FREE)
    assert len(await zettle.orders()) == 1

  async def test_releases_the_claim_after_a_statement_the_database_refused(self, zettle: Zettle) -> None:
    async def broken(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    # The rollback that recovers the session also takes the test's own rows, so the release is read off its statement.
    releases: list[DbResult] = []
    update = ZettleRepository.update_connection

    async def recorded(repository: ZettleRepository, connection_id: str, **columns: Any) -> DbResult:
      result = await update(repository, connection_id, **columns)
      if "sync_lock_until" in columns:
        releases.append(result)
      return result

    zettle.monkeypatch.setattr(ZettleRepository, "update_connection", recorded)
    zettle.monkeypatch.setattr(ingest, "upsert_webshop_orders", broken)
    zettle.pages = [zettle.page(sale())]
    connection = await zettle.connect()
    with pytest.raises(DBAPIError):
      await sync_zettle_purchases(zettle.session, connection)
    assert [release.error for release in releases] == [None]
