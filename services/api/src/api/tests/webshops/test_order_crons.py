"""Ports of the four nightly feed crons' route tests, now actors over run_webshop_order_cron:
src/app/api/extensions/shopify/orders/cron/__tests__/route.test.ts (8 of 9), stripe/transactions/cron/__tests__/route.test.ts
(10 of 11), woocommerce/orders/cron/__tests__/route.test.ts (2) and zettle/orders/cron/__tests__/route.test.ts (3).

The two 401 cases have no counterpart: a cron is an actor, there is no CRON_SECRET. The connections are rows and the
provider sync, which webshops.api.02 to 04 port, is a recorder. `runner` at the end covers what those suites left to
order-cron.ts itself: the failure note, the budget, the cursor order and the unconfigured report."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.companies import capabilities
from api.models.user import User
from api.settings import settings
from api.shopify import jobs as shopify_jobs
from api.shopify import order_sync as shopify_sync
from api.stripe_payments import jobs as stripe_jobs
from api.stripe_payments import transaction_sync
from api.stripe_payments.transaction_sync import StripeTransactionSyncSummary
from api.tests.fixtures.pg import insert_company
from api.tests.salary.conftest import refuse, rename_table
from api.tests.webshops.conftest import cron_context, enable, insert, row
from api.webshop_orders.order_cron import TIME_BUDGET_MS, OrderSyncSummary, WebshopOrderCronSpec, failure_note, run_webshop_order_cron
from api.woocommerce import connect
from api.woocommerce import jobs as woocommerce_jobs
from api.woocommerce import order_sync as woocommerce_sync
from api.zettle import jobs as zettle_jobs
from api.zettle import order_sync as zettle_sync
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
SKIPPED = {"skipped": True, "reason": "extension_disabled", "processed": 0}


class Sync:
  """The provider sync: answers `answers` in order (the last repeats) and records its calls."""

  def __init__(self, *answers: Any) -> None:
    self.answers = list(answers)
    self.calls: list[tuple[Any, ...]] = []
    self.kwargs: list[dict[str, Any]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append(args)
    self.kwargs.append(kwargs)
    answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
    if isinstance(answer, BaseException):
      raise answer
    return answer


class World:
  def __init__(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user, self.monkeypatch = session, user, monkeypatch
    self.companies = 0

  async def connection(self, table: str, **columns: Any) -> dict[str, Any]:
    """An active, opted-in connection of a company of its own; each one's cursor is younger than the one before."""
    self.companies += 1
    company = await insert_company(self.session, self.user.id, name=f"Butik {self.companies} AB")
    cursor = "last_balance_txn_synced_at" if table == "stripe_connections" else "last_order_synced_at"
    identity: dict[str, dict[str, Any]] = {
      "shopify_connections": {"shop_domain": f"butik-{self.companies}.myshopify.com", "client_id_encrypted": "x", "client_secret_encrypted": "x"},
      "stripe_connections": {"stripe_account_id": f"acct_{self.companies}"},
      "woocommerce_connections": {
        "store_url": f"https://butik-{self.companies}.example.se",
        "consumer_key_encrypted": "x",
        "consumer_secret_encrypted": "x",
        "browser_confirmed_at": EPOCH,
      },
      "zettle_connections": {"organization_uuid": f"org-{self.companies}", "refresh_token_encrypted": "x"},
    }
    values = {
      "company_id": company,
      "user_id": self.user.id,
      "status": "active",
      "transaction_sync_enabled": True,
      cursor: EPOCH + timedelta(minutes=self.companies),
      **identity[table],
      **columns,
    }
    row_id = await insert(self.session, table, **values)
    return {"id": str(row_id), "company_id": str(company)}

  def entitled(self, predicate: Callable[[str], bool]) -> None:
    async def has_capability(_session: AsyncSession, company_id: UUID | str, _capability: str, **_: Any) -> bool:
      return predicate(str(company_id))

    self.monkeypatch.setattr(capabilities, "has_capability", has_capability)


@pytest.fixture
def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "k")
  monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "k")
  monkeypatch.setattr(settings, "ZETTLE_CREDENTIALS_ENCRYPTION_KEY", "k")
  monkeypatch.setattr(settings, "ZETTLE_CLIENT_ID", "id")
  monkeypatch.setattr(settings, "ZETTLE_CLIENT_SECRET", "secret")
  monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_123")
  monkeypatch.setattr(settings, "STRIPE_CONNECT_CLIENT_ID", "ca_123")
  enable(monkeypatch, "shopify", "stripe", "woocommerce", "zettle")
  built = World(session, user, monkeypatch)
  built.entitled(lambda _company: True)
  return built


async def run(world: World, spec: WebshopOrderCronSpec, **kwargs: Any) -> dict[str, Any]:
  return await run_webshop_order_cron(world.session, cron_context(), spec, **kwargs)


class TestShopifyOrders:
  @pytest.fixture
  def sync(self, monkeypatch: pytest.MonkeyPatch) -> Sync:
    recorder = Sync(OrderSyncSummary(inserted=2))
    monkeypatch.setattr(shopify_sync, "sync_shopify_orders", recorder)
    return recorder

  async def test_skipped_when_the_extension_is_not_enabled(self, world: World, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)
    assert await shopify_jobs.run_orders_cron() == SKIPPED
    assert sync.calls == []

  async def test_noop_when_the_encryption_key_is_not_configured(self, world: World, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.connection("shopify_connections")
    monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "")
    assert await run(world, shopify_jobs.order_cron_spec()) == {"message": "Shopify not configured", "processed": 0}
    assert sync.calls == []

  async def test_fails_loudly_when_the_connection_query_errors(self, world: World, sync: Sync) -> None:
    await rename_table(world.session, "shopify_connections")
    with pytest.raises(DBAPIError):
      await run(world, shopify_jobs.order_cron_spec())

  async def test_syncs_each_eligible_connection_and_reports_the_totals(self, world: World, sync: Sync) -> None:
    connections = [await world.connection("shopify_connections"), await world.connection("shopify_connections")]
    body = await run(world, shopify_jobs.order_cron_spec())
    assert (body["processed"], body["inserted"]) == (2, 4)
    assert [c[1]["id"] for c in sync.calls] == [c["id"] for c in connections]
    assert sync.calls[0][0] is world.session
    # One deadline, shared by both.
    assert isinstance(sync.calls[0][3], int)
    assert sync.calls[0][3] == sync.calls[1][3]

  async def test_skips_connections_whose_company_is_not_entitled(self, world: World, sync: Sync) -> None:
    await world.connection("shopify_connections")
    world.entitled(lambda _company: False)
    assert (await run(world, shopify_jobs.order_cron_spec()))["processed"] == 0
    assert sync.calls == []

  async def test_records_a_failed_connection_without_aborting_the_run(self, world: World, sync: Sync) -> None:
    await world.connection("shopify_connections")
    await world.connection("shopify_connections")
    sync.answers = [RuntimeError("store on fire"), OrderSyncSummary(inserted=1)]
    body = await run(world, shopify_jobs.order_cron_spec())
    assert body["processed"] == 2
    assert [r["status"] for r in body["results"]] == ["error", "synced"]

  async def test_marks_a_revoked_connection_in_the_results(self, world: World, sync: Sync) -> None:
    await world.connection("shopify_connections")
    sync.answers = [OrderSyncSummary(revoked=True)]
    assert (await run(world, shopify_jobs.order_cron_spec()))["results"][0]["status"] == "revoked"

  async def test_pages_past_a_front_of_non_entitled_connections(self, world: World, sync: Sync) -> None:
    for _ in range(101):
      await world.connection("shopify_connections")
    entitled = await world.connection("shopify_connections")
    world.entitled(lambda company: company == entitled["company_id"])
    assert (await run(world, shopify_jobs.order_cron_spec()))["processed"] == 1
    assert [c[1]["id"] for c in sync.calls] == [entitled["id"]]


class TestStripeTransactions:
  @pytest.fixture
  def sync(self, monkeypatch: pytest.MonkeyPatch) -> Sync:
    recorder = Sync(StripeTransactionSyncSummary(fetched=3, imported=2, duplicates=1))
    monkeypatch.setattr(transaction_sync, "sync_stripe_balance_transactions", recorder)
    return recorder

  async def test_skipped_when_the_extension_is_not_enabled(self, world: World, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)
    assert await stripe_jobs.run_transactions_cron() == SKIPPED

  async def test_noop_when_stripe_connect_is_not_configured(self, world: World, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "STRIPE_CONNECT_CLIENT_ID", "")
    assert await run(world, stripe_jobs.transaction_cron_spec()) == {"message": "Stripe Connect not configured", "processed": 0}

  async def test_noop_when_no_connection_has_transaction_sync_enabled(self, world: World, sync: Sync) -> None:
    await world.connection("stripe_connections", transaction_sync_enabled=False)
    await world.connection("stripe_connections", status="revoked")
    body = await run(world, stripe_jobs.transaction_cron_spec())
    assert body == {"message": "No connections with transaction sync enabled", "processed": 0}
    assert sync.calls == []

  async def test_orders_the_candidates_by_the_feed_cursor_oldest_first(self, world: World, sync: Sync) -> None:
    newest = await world.connection("stripe_connections", last_balance_txn_synced_at=EPOCH + timedelta(days=2))
    oldest = await world.connection("stripe_connections", last_balance_txn_synced_at=EPOCH)
    never = await world.connection("stripe_connections", last_balance_txn_synced_at=None)
    await run(world, stripe_jobs.transaction_cron_spec())
    assert [c[1]["id"] for c in sync.calls] == [never["id"], oldest["id"], newest["id"]]

  async def test_syncs_entitled_connections_and_counts_imported_rows(self, world: World, sync: Sync) -> None:
    one, two = await world.connection("stripe_connections"), await world.connection("stripe_connections")
    body = await run(world, stripe_jobs.transaction_cron_spec())
    assert body == {
      "processed": 2,
      "inserted": 4,
      "results": [
        {"connectionId": one["id"], "inserted": 2, "updated": 0, "status": "synced"},
        {"connectionId": two["id"], "inserted": 2, "updated": 0, "status": "synced"},
      ],
    }
    # The run's deadline is shared, so each connection takes only its share of it (accounted#209).
    assert all(isinstance(c[3], int) for c in sync.calls)
    assert sync.kwargs == [{"fair_share": True}, {"fair_share": True}]

  async def test_reaches_entitled_connections_behind_more_than_50_non_entitled_ones(self, world: World, sync: Sync) -> None:
    for _ in range(60):
      await world.connection("stripe_connections")
    paid = await world.connection("stripe_connections")
    world.entitled(lambda company: company == paid["company_id"])
    body = await run(world, stripe_jobs.transaction_cron_spec())
    assert len(sync.calls) == 1
    assert body["results"] == [{"connectionId": paid["id"], "inserted": 2, "updated": 0, "status": "synced"}]

  async def test_syncs_every_entitled_connection_while_there_is_time_also_past_50(self, world: World, sync: Sync) -> None:
    # As in production, connections that are not entitled sit among the entitled (crm#2164).
    paid: list[dict[str, Any]] = []
    for i in range(51):
      if i < 13:
        await world.connection("stripe_connections")
      paid.append(await world.connection("stripe_connections"))
    companies = {connection["company_id"] for connection in paid}
    world.entitled(lambda company: company in companies)
    with capture_logs() as logs:
      body = await run(world, stripe_jobs.transaction_cron_spec())
    assert [c[1]["id"] for c in sync.calls] == [connection["id"] for connection in paid]
    assert body["processed"] == 51
    [summary] = [entry for entry in logs if entry["event"] == "stripe order sync summary"]
    assert (summary["processed"], summary["scanned"]) == (51, 64)

  async def test_marks_a_connection_stripe_reports_as_revoked(self, world: World, sync: Sync) -> None:
    one = await world.connection("stripe_connections")
    sync.answers = [StripeTransactionSyncSummary(revoked=True)]
    body = await run(world, stripe_jobs.transaction_cron_spec())
    assert body["results"] == [{"connectionId": one["id"], "inserted": 0, "updated": 0, "status": "revoked"}]

  async def test_isolates_a_failing_connection_and_keeps_processing_the_rest(self, world: World, sync: Sync) -> None:
    one, two = await world.connection("stripe_connections"), await world.connection("stripe_connections")
    sync.answers = [RuntimeError("stripe boom"), StripeTransactionSyncSummary(fetched=1, imported=1)]
    body = await run(world, stripe_jobs.transaction_cron_spec())
    assert body["results"] == [
      {"connectionId": one["id"], "inserted": 0, "updated": 0, "status": "error"},
      {"connectionId": two["id"], "inserted": 1, "updated": 0, "status": "synced"},
    ]

  async def test_reports_rows_the_sync_could_not_import_as_an_error(self, world: World, sync: Sync) -> None:
    one = await world.connection("stripe_connections")
    sync.answers = [StripeTransactionSyncSummary(fetched=4, imported=2, errors=2)]
    with capture_logs() as logs:
      await run(world, stripe_jobs.transaction_cron_spec())
    [error] = [entry for entry in logs if entry["log_level"] == "error"]
    assert (error["event"], error["connectionId"], error["companyId"], error["errors"]) == (
      "stripe sync left rows unwritten",
      one["id"],
      one["company_id"],
      2,
    )
    [summary] = [entry for entry in logs if entry["event"] == "stripe order sync summary"]
    assert summary["rowErrors"] == 2

  async def test_logs_no_error_for_a_clean_sync(self, world: World, sync: Sync) -> None:
    await world.connection("stripe_connections")
    with capture_logs() as logs:
      await run(world, stripe_jobs.transaction_cron_spec())
    assert [entry for entry in logs if entry["log_level"] == "error"] == []


class TestWooCommerceOrders:
  @pytest.fixture
  def sync(self, monkeypatch: pytest.MonkeyPatch) -> Sync:
    recorder = Sync(OrderSyncSummary(inserted=3))
    monkeypatch.setattr(woocommerce_sync, "sync_woocommerce_orders", recorder)
    return recorder

  async def test_sweeps_stale_handshakes_before_it_selects_the_active_connections(self, world: World, sync: Sync) -> None:
    pending = {"status": "pending", "browser_confirmed_at": None, "transaction_sync_enabled": True}
    stale = await world.connection("woocommerce_connections", **pending, created_at=datetime.now(UTC) - timedelta(minutes=16))
    fresh = await world.connection("woocommerce_connections", **pending)
    body = await run(world, woocommerce_jobs.order_cron_spec())
    # Only ACTIVE rows with the feed on are ever handed to the sync.
    assert body["processed"] == 0
    assert sync.calls == []
    parked = await row(world.session, "woocommerce_connections", stale["id"])
    assert (parked["status"], parked["error_message"]) == ("error", connect.HANDSHAKE_EXPIRED_MESSAGE)
    assert (parked["consumer_key_encrypted"], parked["consumer_secret_encrypted"]) == (None, None)
    assert (await row(world.session, "woocommerce_connections", fresh["id"]))["status"] == "pending"

  async def test_still_syncs_when_the_sweep_fails(self, world: World, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(_session: AsyncSession) -> connect.StaleSweep:
      return connect.StaleSweep(0, {"code": "57014", "message": "canceled"})

    monkeypatch.setattr(connect, "expire_stale_handshakes", failing)
    connection = await world.connection("woocommerce_connections")
    body = await run(world, woocommerce_jobs.order_cron_spec())
    assert (body["processed"], body["inserted"]) == (1, 3)
    assert sync.calls[0][1]["id"] == connection["id"]


class TestZettleOrders:
  @pytest.fixture
  def sync(self, monkeypatch: pytest.MonkeyPatch) -> Sync:
    recorder = Sync(OrderSyncSummary(inserted=2))
    monkeypatch.setattr(zettle_sync, "sync_zettle_purchases", recorder)
    return recorder

  async def test_skipped_when_the_extension_is_disabled(self, world: World, sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)
    assert await zettle_jobs.run_orders_cron() == SKIPPED
    assert sync.calls == []

  async def test_syncs_entitled_active_connections(self, world: World, sync: Sync) -> None:
    await world.connection("zettle_connections")
    body = await run(world, zettle_jobs.order_cron_spec())
    assert (body["processed"], body["inserted"], len(sync.calls)) == (1, 2, 1)

  async def test_pages_past_non_entitled_connections_without_touching_their_cursor(self, world: World, sync: Sync) -> None:
    skipped = [await world.connection("zettle_connections") for _ in range(50)]
    entitled = await world.connection("zettle_connections")
    world.entitled(lambda company: company == entitled["company_id"])
    assert (await run(world, zettle_jobs.order_cron_spec()))["processed"] == 1
    assert [c[1]["id"] for c in sync.calls] == [entitled["id"]]
    assert (await row(world.session, "zettle_connections", skipped[0]["id"]))["last_order_synced_at"] == EPOCH + timedelta(minutes=1)


class TestRunner:
  @pytest.fixture
  def sync(self, monkeypatch: pytest.MonkeyPatch) -> Sync:
    recorder = Sync(OrderSyncSummary(inserted=1))
    monkeypatch.setattr(shopify_sync, "sync_shopify_orders", recorder)
    return recorder

  async def note(self, world: World, connection: dict[str, Any]) -> str | None:
    return (await row(world.session, "shopify_connections", connection["id"]))["error_message"]

  async def test_a_failed_sync_leaves_its_note_and_the_next_clean_one_clears_it(self, world: World, sync: Sync) -> None:
    connection = await world.connection("shopify_connections")
    sync.answers = [RuntimeError("ECONNRESET")]
    await run(world, shopify_jobs.order_cron_spec())
    assert await self.note(world, connection) == ("Den senaste automatiska hämtningen från Shopify misslyckades. Vi försöker igen nästa natt.")
    sync.answers = [OrderSyncSummary(deadline_reached=True)]
    await run(world, shopify_jobs.order_cron_spec())
    assert await self.note(world, connection) is not None
    sync.answers = [OrderSyncSummary()]
    await run(world, shopify_jobs.order_cron_spec())
    assert await self.note(world, connection) is None

  async def test_a_failed_sync_never_replaces_a_revoked_connections_own_text(self, world: World, sync: Sync) -> None:
    connection = await world.connection("shopify_connections")

    async def revoke_and_throw(session: AsyncSession, row_: dict[str, Any], *_: Any) -> OrderSyncSummary:
      await session.execute(text("UPDATE shopify_connections SET status = 'revoked', error_message = 'Återkallad' WHERE id = :id"), {"id": row_["id"]})
      raise RuntimeError("401")

    world.monkeypatch.setattr(shopify_sync, "sync_shopify_orders", revoke_and_throw)
    await run(world, shopify_jobs.order_cron_spec())
    assert await self.note(world, connection) == "Återkallad"

  async def test_stops_at_the_budget_and_reports_a_locked_connection(self, world: World, sync: Sync) -> None:
    first = await world.connection("shopify_connections")
    await world.connection("shopify_connections")
    sync.answers = [OrderSyncSummary(locked=True)]
    clock = iter([0, 1, TIME_BUDGET_MS])
    body = await run(world, shopify_jobs.order_cron_spec(), now=lambda: next(clock))
    assert body["results"] == [{"connectionId": first["id"], "inserted": 0, "updated": 0, "status": "locked"}]
    assert sync.calls[0][3] == TIME_BUDGET_MS

  async def test_clears_the_note_of_the_connections_the_budget_reached_and_leaves_the_rest_for_the_next_night(self, world: World, sync: Sync) -> None:
    earlier = failure_note("Shopify", RuntimeError("boom"))
    connections = [await world.connection("shopify_connections", error_message=earlier) for _ in range(5)]
    clock = 0

    async def a_third_of_the_budget(*_: Any) -> OrderSyncSummary:
      nonlocal clock
      clock += TIME_BUDGET_MS // 3
      return OrderSyncSummary(inserted=1)

    world.monkeypatch.setattr(shopify_sync, "sync_shopify_orders", a_third_of_the_budget)
    with capture_logs() as logs:
      body = await run(world, shopify_jobs.order_cron_spec(), now=lambda: clock)
    assert [result["connectionId"] for result in body["results"]] == [c["id"] for c in connections[:3]]
    assert [await self.note(world, c) for c in connections] == [None, None, None, earlier, earlier]
    [stopped] = [entry for entry in logs if entry["event"] == "time budget reached"]
    assert (stopped["processedSoFar"], stopped["scanned"]) == (3, 3)

  async def test_an_unconfigured_installation_reports_an_error_only_when_a_connection_expects_a_sync(self, world: World, sync: Sync) -> None:
    world.monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "")
    with capture_logs() as quiet:
      await run(world, shopify_jobs.order_cron_spec())
    await world.connection("shopify_connections")
    with capture_logs() as loud:
      await run(world, shopify_jobs.order_cron_spec())
    assert [entry["log_level"] for entry in quiet] == ["info"]
    assert [(entry["log_level"], entry["connections"], entry["alert"]) for entry in loud] == [("error", 1, True)]

  async def test_an_unconfigured_installation_reports_an_error_when_its_connections_cannot_be_counted(self, world: World, sync: Sync) -> None:
    world.monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "")
    await rename_table(world.session, "shopify_connections")
    with capture_logs() as logs:
      body = await run(world, shopify_jobs.order_cron_spec())
    assert body == {"message": "Shopify not configured", "processed": 0}
    [error] = [entry for entry in logs if entry["log_level"] == "error"]
    assert (error["event"], error["extensionId"], error["alert"]) == (
      "Shopify is not configured, and its connections could not be counted",
      "shopify",
      True,
    )
    assert "shopify_connections" in error["error"]
    assert sync.calls == []

  async def test_writes_nothing_for_a_healthy_connection_and_leaves_a_revoked_one_its_own_text(self, world: World, sync: Sync) -> None:
    own_text = "Butiken avvisade appens uppgifter. Anslut butiken igen."
    healthy = await world.connection("shopify_connections")
    revoked = await world.connection("shopify_connections", error_message=own_text)

    async def row_versions() -> list[Any]:
      # Any UPDATE moves the row to a new ctid, also one that changes nothing.
      return list(await world.session.scalars(text("SELECT CAST(ctid AS text) FROM shopify_connections ORDER BY last_order_synced_at")))

    before = await row_versions()
    sync.answers = [OrderSyncSummary(), OrderSyncSummary(revoked=True)]
    body = await run(world, shopify_jobs.order_cron_spec())
    assert [result["status"] for result in body["results"]] == ["synced", "revoked"]
    assert await self.note(world, healthy) is None
    assert await self.note(world, revoked) == own_text
    assert await row_versions() == before

  async def test_the_note_is_cut_at_400_characters(self) -> None:
    swedish = "Kunde inte läsa beställningarna från butiken eftersom anslutningen inte är godkänd. " * 8
    assert len(failure_note("Shopify", ValueError(swedish))) == 400

  async def test_the_note_keeps_a_sentence_written_for_the_user_and_drops_provider_english(self) -> None:
    prefix = "Den senaste automatiska hämtningen från Zettle misslyckades."
    written = "Zettle svarade inte. Kontrollera att kontot är aktivt."
    assert failure_note("Zettle", RuntimeError(written)) == f"{prefix} {written}"
    for raw in ("No such checkout session: cs_123", "fetch failed", "Request failed with status 502"):
      assert failure_note("Zettle", RuntimeError(raw)) == f"{prefix} Vi försöker igen nästa natt."

  async def test_a_database_error_is_noted_as_its_sentence_also_over_the_same_note(self, world: World, sync: Sync) -> None:
    connection = await world.connection("shopify_connections")
    note = "Den senaste automatiska hämtningen från Shopify misslyckades. En post med samma uppgifter finns redan."

    async def cleared_and_refused(session: AsyncSession, *_: Any) -> OrderSyncSummary:
      await session.execute(text("UPDATE shopify_connections SET error_message = NULL WHERE id = :id"), {"id": connection["id"]})
      async with session.begin_nested():
        await session.execute(text("INSERT INTO shopify_connections SELECT * FROM shopify_connections WHERE id = :id"), {"id": connection["id"]})
      raise AssertionError("unreachable")

    world.monkeypatch.setattr(shopify_sync, "sync_shopify_orders", cleared_and_refused)
    for _ in range(2):
      await run(world, shopify_jobs.order_cron_spec())
      assert await self.note(world, connection) == note

  async def test_a_note_that_cannot_be_stored_does_not_fail_the_run(self, world: World, sync: Sync) -> None:
    connection = await world.connection("shopify_connections")
    sync.answers = [RuntimeError("boom")]
    await refuse(world.session, "shopify_connections")
    with capture_logs() as logs:
      body = await run(world, shopify_jobs.order_cron_spec())
    assert [result["status"] for result in body["results"]] == ["error"]
    assert await self.note(world, connection) is None
    [failed] = [entry for entry in logs if entry["log_level"] == "error"]
    assert (failed["event"], failed["connectionId"], failed["companyId"]) == (
      "shopify order sync failed for connection",
      connection["id"],
      connection["company_id"],
    )
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert (warning["event"], warning["connectionId"]) == ("could not write the sync failure text on the connection", connection["id"])
