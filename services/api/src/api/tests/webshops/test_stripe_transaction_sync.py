"""Port of the sync cases of src/extensions/general/stripe/__tests__/transaction-sync.test.ts (the mapping cases are in
test_stripe_balance_rows.py, the Managed Payments ones in test_stripe_managed_payments.py)."""

import dataclasses
import time
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import ledger_balance
from api.companies import capabilities
from api.events.bus import event_bus
from api.events.types import CoreEvent, StripeDisconnected
from api.models.user import User
from api.sie import account_sync
from api.stripe_payments import jobs, transaction_sync
from api.stripe_payments.transaction_sync import STRIPE_HISTORY_TOO_LARGE_MESSAGE
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import upsert_settings
from api.tests.webshops.conftest import cron_context, enable
from api.tests.webshops.stripe_fakes import connect_account
from api.tests.webshops.stripe_feed import CONNECTED_AT, CREATED, DAY, Feed, amounts, charge, charges, iso, ms, payout, permission_error, refund, sec
from api.webshop_orders.order_cron import failure_note, run_webshop_order_cron
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OPTIONS = {"stripe_account": "acct_1"}
BOUNDED = {**OPTIONS, "max_network_retries": 1}
BUDGET_MS = 240_000
CONNECTED = sec(CONNECTED_AT)
FAILURE_NOTE = f"Den senaste automatiska hämtningen från Stripe Connect misslyckades. {STRIPE_HISTORY_TOO_LARGE_MESSAGE}"


@pytest.fixture
def feed(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Feed:
  return Feed(session, company, user, monkeypatch, "2026-07-23T10:00:00.000Z")


@pytest.fixture
def chart_sync(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy({"error": None})
  monkeypatch.setattr(account_sync, "sync_mapped_accounts", spy)
  return spy


async def book_on_1686(feed: Feed, day: date) -> None:
  period = await insert_fiscal_period(feed.session, feed.user.id, feed.company)
  await insert_posted_journal_entry(
    feed.session,
    Seeded(user_id=feed.user.id, company_id=feed.company, fiscal_period_id=period),
    voucher_number=1,
    entry_date=day,
    lines=(Line("1686", debit_amount=1000), Line("3001", credit_amount=1000)),
  )


class TestFirstRunAfterConnecting:
  """crm#1344. Connected 2026-10-17T23:17:34Z = 01:17 on 18 October in Stockholm (CEST)."""

  AT = "2026-10-17T23:17:34.194Z"
  AT_SEC = sec(AT)
  DAY_START = sec("2026-10-17T22:00:00Z")
  BEFORE_CONNECTING = 1_792_278_055
  """The charge from the ticket: 23:00:55Z, 17 minutes before connecting."""
  LAST_PAYOUT = sec("2026-10-15T03:00:00Z")

  @pytest.fixture(autouse=True)
  def _clock(self, feed: Feed) -> None:
    feed.clock.set("2026-10-20T03:30:00.000Z")

  async def connected(self, feed: Feed) -> dict[str, Any]:
    return await feed.connection(self.AT, connected_at=self.AT)

  async def test_starts_at_swedish_midnight_of_the_connection_day_when_1686_carries_the_balance(self, feed: Feed) -> None:
    # The books hold the Stripe balance up to the day before: a payment made earlier the connection day is not lost between the two.
    await book_on_1686(feed, date(2026, 10, 17))
    feed.stripe.holds(charge(id="txn_night", created=self.BEFORE_CONNECTING))
    summary = await feed.sync(await self.connected(feed))
    assert feed.stripe.windows[0][0] == self.DAY_START
    # The ledger already answers it: Stripe's payouts are never asked.
    assert feed.stripe.payout_calls == []
    assert summary.fetched == 1
    assert (feed.rows[0]["date"], feed.rows[0]["external_id"]) == ("2026-10-18", "stripe_acct_1_txn_night")

  async def test_a_balance_booked_on_the_start_day_itself_is_not_carried(self, feed: Feed) -> None:
    await book_on_1686(feed, date(2026, 10, 18))
    await feed.sync(await self.connected(feed))
    assert len(feed.stripe.payout_calls) == 1

  async def test_treats_a_failed_ledger_read_like_a_carried_balance(self, feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_balance, "sum_account_balance", AsyncSpy(None))
    await feed.sync(await self.connected(feed))
    assert feed.stripe.windows[0][0] == self.DAY_START
    assert feed.stripe.payout_calls == []

  async def test_reads_what_was_still_on_the_balance_at_the_connection_moment_when_1686_is_empty(self, feed: Feed) -> None:
    paid, before, after = self.LAST_PAYOUT, self.BEFORE_CONNECTING, self.AT_SEC
    # It took everything payable by then; anything payable later was still on the balance.
    feed.stripe.payouts = [paid, paid - DAY]
    feed.stripe.holds(
      # Paid out on the 15th: in the bank, booked from there.
      charge(id="txn_paid", created=paid - 8 * DAY, available_on=paid - DAY),
      # 1 500 more of those: more than one window holds, so a window that could be halved would be.
      *charges(1_500, paid - 31 * DAY, paid - 8 * DAY, "txn_paid_early"),
      # The payout itself, before connecting: booked from the bank deposit.
      payout(id="txn_po_last", created=paid, available_on=paid),
      # Charged before the last payout but payable only after it: the next payout carries it out against 1686.
      charge(id="txn_pending", created=paid - 2 * DAY, available_on=paid + 5 * DAY),
      charge(id="txn_night", created=before, available_on=before + 7 * DAY),
      charge(id="txn_after", created=after + 3600, available_on=after + 8 * DAY),
    )
    summary = await feed.sync(await self.connected(feed))
    # Payouts before the connection moment, on the connected account.
    assert feed.stripe.payout_calls == [({"created": {"lt": after}, "limit": 100}, OPTIONS)]
    # The sweep is one window up to the connection moment, never halved: it reaches back far enough for a charge held up to the longest
    # payout delay. The feed goes on from the connection moment.
    assert feed.stripe.windows == [(paid - 31 * DAY, after), (after, feed.clock() // 1000)]
    assert feed.ingested_ids == [["txn_pending", "txn_night"], ["txn_after"]]
    assert (summary.fetched, summary.imported) == (3, 6)
    # No cursor write ever lands before the connection moment: a stopped first run must rerun as a first run, not read as a backfill.
    assert feed.cursor_writes
    assert all(ms(written) >= ms(self.AT) for written in feed.cursor_writes)

  async def test_keeps_a_pre_connection_chunk_without_moving_the_seeded_cursor_back(self, feed: Feed) -> None:
    feed.stripe.payouts = [self.LAST_PAYOUT]
    feed.stripe.holds(charge(id="txn_night", created=self.BEFORE_CONNECTING, available_on=self.BEFORE_CONNECTING + DAY))
    await feed.sync(await self.connected(feed))
    assert feed.ingested_ids == [["txn_night"]]
    # Only the run-start watermark is written; the chunk at 23:00Z is not.
    assert feed.cursor_writes == ["2026-10-20T03:30:00.000Z"]

  async def test_reads_the_lookback_in_full_when_the_account_had_no_payout_before_connecting(self, feed: Feed) -> None:
    feed.stripe.holds(charge(id="txn_old", created=self.AT_SEC - 20 * DAY, available_on=self.AT_SEC - 13 * DAY), payout(id="txn_po", created=self.AT_SEC - DAY))
    summary = await feed.sync(await self.connected(feed))
    assert feed.stripe.windows[0][0] == self.AT_SEC - 90 * DAY
    assert summary.fetched == 1

  async def test_falls_back_to_the_connection_day_when_stripe_will_not_list_payouts(self, feed: Feed) -> None:
    feed.stripe.payouts = RuntimeError("boom")
    await feed.sync(await self.connected(feed))
    assert feed.stripe.windows[0][0] == self.DAY_START

  async def test_marks_the_connection_revoked_when_the_payout_list_says_access_is_gone(self, feed: Feed) -> None:
    feed.stripe.payouts = permission_error()
    assert (await feed.sync(await self.connected(feed))).revoked is True
    assert feed.stripe.lists == []

  async def test_floors_the_open_balance_window_at_the_first_swedish_day_after_the_lock_date(self, feed: Feed) -> None:
    await upsert_settings(feed.session, feed.company, feed.user.id, bookkeeping_locked_through=date(2026, 9, 30))
    await feed.sync(await self.connected(feed))
    assert feed.stripe.windows[0][0] == sec("2026-09-30T22:00:00Z")


class TestWhereARunStarts:
  BACKFILL = "2025-12-31T23:00:00.000Z"
  """A backfill to 1 January: Swedish midnight, as the backfill route sets it."""

  async def test_treats_a_legacy_null_cursor_as_a_first_run(self, feed: Feed) -> None:
    feed.stripe.holds(charge())
    await feed.sync(await feed.connection())
    # Empty 1686, no payout: the open-balance lookback from the connection.
    assert feed.stripe.windows[0][0] == CONNECTED - 90 * DAY

  async def test_clamps_the_overlap_at_the_connection_moment_while_still_within_a_day_of_it(self, feed: Feed) -> None:
    await feed.sync(await feed.connection("2026-07-01T12:00:00.000Z"))
    assert feed.stripe.windows[0][0] == CONNECTED

  async def test_honours_a_backfill_day_exactly_when_1686_already_carries_the_balance_before_it(self, feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    balance = AsyncSpy(-120)
    monkeypatch.setattr(ledger_balance, "sum_account_balance", balance)
    await feed.sync(await feed.connection(self.BACKFILL))
    assert feed.stripe.windows[0][0] == sec(self.BACKFILL)
    [(args, kwargs)] = balance.calls
    assert (args[1:], kwargs) == ((str(feed.company), "1686"), {"before_date": "2026-01-01"})
    assert feed.stripe.payout_calls == []

  async def test_reads_the_balance_still_unpaid_on_a_backfill_day_when_1686_is_empty_before_it(self, feed: Feed) -> None:
    # The chosen day must not cut through the Stripe balance either: the first payout after it carries that money out against 1686.
    last_payout, start = sec("2025-12-30T03:00:00Z"), sec(self.BACKFILL)
    feed.stripe.payouts = [last_payout]
    feed.stripe.holds(
      charge(id="txn_paid_out", created=last_payout - 9 * DAY, available_on=last_payout - DAY),
      charge(id="txn_unpaid", created=start - 3600, available_on=start + 6 * DAY),
    )
    summary = await feed.sync(await feed.connection(self.BACKFILL))
    assert feed.stripe.payout_calls == [({"created": {"lt": start}, "limit": 100}, OPTIONS)]
    assert feed.stripe.windows[0][0] == last_payout - 31 * DAY
    assert summary.fetched == 1
    assert (feed.rows[0]["external_id"], feed.rows[0]["date"]) == ("stripe_acct_1_txn_unpaid", "2025-12-31")

  async def test_floors_a_backfill_window_at_swedish_midnight_after_the_company_lock_date(self, feed: Feed) -> None:
    await upsert_settings(feed.session, feed.company, feed.user.id, bookkeeping_locked_through=date(2026, 6, 30))
    await feed.sync(await feed.connection("2026-01-01T00:00:00.000Z"))
    # Rows are dated on the Swedish day, and 1 July starts at 22:00Z (CEST).
    assert feed.stripe.windows[0][0] == sec("2026-06-30T22:00:00Z")

  async def test_polls_from_the_cursor_minus_the_24h_overlap_on_later_runs(self, feed: Feed) -> None:
    await feed.sync(await feed.connection("2026-07-20T00:00:00.000Z"))
    assert feed.stripe.windows[0][0] == sec("2026-07-19T00:00:00Z")

  async def test_floors_a_later_run_at_the_lock_date_too(self, feed: Feed) -> None:
    await upsert_settings(feed.session, feed.company, feed.user.id, bookkeeping_locked_through=date(2026, 7, 19))
    await feed.sync(await feed.connection("2026-07-20T00:00:00.000Z"))
    assert feed.stripe.windows[0][0] == sec("2026-07-19T22:00:00Z")


class TestImport:
  async def test_seeds_1686_into_the_chart_until_the_cursor_has_passed_the_connection_moment(self, feed: Feed, chart_sync: AsyncSpy) -> None:
    feed.stripe.holds(charge())
    connection = await feed.connection(CONNECTED_AT)
    await feed.sync(connection)
    assert len(chart_sync.calls) == 1
    # Later run: the one-time setup stops although the run imports the charge again.
    await feed.sync({**connection, "last_balance_txn_synced_at": "2026-07-05T00:00:00.000Z"})
    assert len(feed.ingested) == 2
    assert len(chart_sync.calls) == 1

  async def test_ingests_the_mapped_rows_onto_the_1686_cash_account_without_auto_categorization(self, feed: Feed) -> None:
    feed.stripe.holds(charge())
    summary = await feed.sync(await feed.connection())
    assert summary.to_wire() == {"fetched": 1, "imported": 2, "duplicates": 0, "errors": 0, "foreignCurrency": 0}
    stored = await feed.transactions()
    assert [(t["ledger_account"], t["currency"], t["import_source"], t["journal_entry_id"]) for t in stored] == [("1686", "SEK", "stripe", None)] * 2
    assert amounts(stored) == [("txn_charge_1", 500), ("txn_charge_1_fee", -14.5)]
    assert await feed.in_chart()
    # stableExternalIds: a Stripe id names one booking for good, so a second identical refund in a later call is no copy of the first.
    assert feed.ingest_options == [{"settlementAccount": "1686", "skipAutoCategorization": True, "stableExternalIds": True}]

  async def test_ingests_only_the_sek_rows_and_counts_the_rest(self, feed: Feed) -> None:
    feed.stripe.holds(charge(), charge(id="txn_usd_1", currency="usd"), payout(id="txn_usd_po", currency="usd"))
    summary = await feed.sync(await feed.connection())
    assert (summary.fetched, summary.foreign_currency) == (3, 2)
    assert [(r["external_id"], r["currency"]) for r in feed.rows] == [("stripe_acct_1_txn_charge_1", "SEK"), ("stripe_acct_1_txn_charge_1_fee", "SEK")]
    [warning] = feed.log.of("warning", "non-SEK balance transactions left out of the feed")
    assert warning["currencies"] == {"USD": 2}

  async def test_ingests_nothing_for_a_run_with_only_non_sek_rows_but_moves_the_cursor_past_them(self, feed: Feed) -> None:
    feed.stripe.holds(charge(id="txn_eur_1", currency="eur", created=CREATED + 4 * DAY))
    summary = await feed.sync(await feed.connection("2026-07-10T00:00:00.000Z"))
    assert (summary.fetched, summary.imported, summary.foreign_currency) == (1, 0, 1)
    assert feed.ingested == []
    assert feed.cursor_writes[-1] == "2026-07-23T10:00:00.000Z"

  async def test_reports_zero_foreign_currency_for_an_all_sek_run(self, feed: Feed) -> None:
    feed.stripe.holds(charge())
    assert (await feed.sync(await feed.connection())).foreign_currency == 0
    assert len(feed.ingested) == 1


class TestCursor:
  async def test_advances_to_the_newest_processed_transaction(self, feed: Feed) -> None:
    feed.stripe.holds(charge(), payout())
    connection = await feed.connection(error_message="Den senaste automatiska hämtningen misslyckades.")
    await feed.sync(connection)
    # Progress also clears a failure the nightly run wrote on the connection.
    assert feed.writes[0] == {
      "id": connection["id"],
      "last_balance_txn_synced_at": datetime.fromtimestamp(CREATED + 3600, UTC),
      "error_message": None,
    }
    assert (await feed.reload(connection["id"]))["error_message"] is None

  async def test_moves_on_to_the_run_start_once_its_windows_are_listed_to_the_end(self, feed: Feed) -> None:
    feed.stripe.holds(charge())
    connection = await feed.connection()
    await feed.sync(connection)
    # The chunk, then the end of each window after it, the last one ending at the run start.
    assert feed.cursor_writes == [iso(CREATED), "2026-07-08T00:00:00.000Z", "2026-07-22T00:00:00.000Z", "2026-07-23T10:00:00.000Z"]
    assert ms((await feed.reload(connection["id"]))["last_balance_txn_synced_at"]) == feed.clock()

  async def test_holds_below_a_chunk_with_a_row_that_failed_to_insert(self, feed: Feed) -> None:
    # Moving on would leave a row that fails two runs in a row outside the 24h overlap for good.
    feed.stripe.holds(charge())
    feed.ingest_answer = {"imported": 1, "duplicates": 0, "errors": 1, "first_error": {"message": "statement timeout", "code": "57014"}}
    connection = await feed.connection("2026-07-05T00:00:00.000Z")
    assert (await feed.sync(connection)).errors == 1
    # Up to just below the failed chunk, and no run-start watermark past it.
    assert feed.cursor_writes == [iso(CREATED - 1)]
    assert feed.log.of("warning", "balance-transaction rows not imported; cursor held below them") == [
      {"connectionId": connection["id"], "errors": 1, "code": "57014", "reason": "statement timeout"}
    ]

  async def test_moves_a_quiet_accounts_cursor_window_by_window_to_the_run_start(self, feed: Feed) -> None:
    # Otherwise it keeps the front of the cron's oldest-cursor-first list.
    summary = await feed.sync(await feed.connection("2026-07-10T00:00:00.000Z"))
    # The 24h overlap as one window, then from the cursor a week, then the rest to the run start.
    days = [sec(f"2026-07-{day:02d}T00:00:00Z") for day in (9, 10, 17)]
    assert feed.stripe.windows == [(days[0], days[1]), (days[1], days[2]), (days[2], sec("2026-07-23T10:00:00Z"))]
    assert feed.cursor_writes == ["2026-07-17T00:00:00.000Z", "2026-07-23T10:00:00.000Z"]
    assert feed.ingested == []
    assert (summary.fetched, summary.deadline_reached) == (0, False)

  async def test_moves_to_the_run_start_when_the_lock_date_leaves_nothing_to_read(self, feed: Feed) -> None:
    await upsert_settings(feed.session, feed.company, feed.user.id, bookkeeping_locked_through=date(2026, 7, 31))
    await feed.sync(await feed.connection("2026-07-10T00:00:00.000Z"))
    assert feed.stripe.lists == []
    assert feed.cursor_writes == ["2026-07-23T10:00:00.000Z"]

  async def test_keeps_the_seeded_cursor_on_a_quiet_first_run(self, feed: Feed) -> None:
    # So the one-time 1686 setup still runs on the first row.
    await feed.sync(await feed.connection(CONNECTED_AT))
    assert feed.writes == []
    assert not await feed.in_chart()

  async def test_stops_before_ingesting_when_the_deadline_already_passed(self, feed: Feed) -> None:
    feed.stripe.holds(charge())
    assert (await feed.sync(await feed.connection(), -1)).deadline_reached is True
    assert (feed.ingested, feed.writes) == ([], [])


class TestBoundedWindowsOldestFirst:
  """accounted#209. A later run: the cursor is a day past the connection moment, so the run reads from 1 July to the run start."""

  LATER = "2026-07-02T00:00:00.000Z"
  FROM = CONNECTED
  NOW = sec("2026-07-23T10:00:00Z")
  WINDOWS = [(FROM, FROM + DAY), (FROM + DAY, FROM + 8 * DAY), (FROM + 8 * DAY, FROM + 22 * DAY), (FROM + 22 * DAY, NOW)]
  """The 24h overlap as one window; from the cursor bounded windows: a week, twice that after a light one, then the rest."""

  async def test_ingests_window_by_window_moving_the_cursor_to_each_windows_end_before_the_next(self, feed: Feed) -> None:
    start = self.FROM
    created = {"txn_e": 22 * DAY + 3600, "txn_c": 9 * DAY, "txn_a": 12 * 3600, "txn_d": 15 * DAY, "txn_b": 3 * DAY}
    feed.stripe.holds(*(charge(id=txn_id, created=start + at, fee=0) for txn_id, at in created.items()))
    cursor_when_listed: list[str | None] = []
    feed.stripe.on_page = lambda: cursor_when_listed.append(feed.cursor_writes[-1] if feed.cursor_writes else None)
    summary = await feed.sync(await feed.connection(self.LATER))
    assert feed.stripe.windows == self.WINDOWS
    assert feed.ingested_ids == [["txn_a"], ["txn_b"], ["txn_c", "txn_d"], ["txn_e"]]
    # Each window is listed only once the one before is in and the cursor stands at its end.
    assert cursor_when_listed == [None, None, iso(start + 8 * DAY), iso(start + 22 * DAY)]
    assert feed.cursor_writes[-1] == iso(self.NOW)
    assert (summary.fetched, summary.deadline_reached) == (5, False)

  async def test_resumes_a_window_cut_mid_listing_on_the_next_run(self, feed: Feed) -> None:
    # After the overlap and the cursor's first week (a page each), 250 transactions in the next window: three pages. Each page takes 25 s
    # and the run has 60 s, so the cut comes inside that window.
    start = self.FROM
    history = [
      charge(id="txn_w1_a", created=start + DAY + 3600, fee=0),
      # Inside the next run's 24h overlap: read twice, stored once.
      charge(id="txn_w1_b", created=start + 7 * DAY + 12 * 3600, fee=0),
      *charges(250, start + 9 * DAY, start + 12 * DAY, "txn_w2"),
      charge(id="txn_w3", created=start + 22 * DAY, fee=0),
    ]
    feed.fast_ingest()
    feed.stripe.holds(*history)
    feed.page_takes(25_000)
    connection = await feed.connection(self.LATER)
    cut = await feed.sync(connection, 60_000)
    # A pause, not a failure: the first window is in and the cursor at its end, the window in flight is not.
    assert cut.deadline_reached is True
    assert list(feed.stored) == ["stripe_acct_1_txn_w1_a", "stripe_acct_1_txn_w1_b"]
    assert feed.cursor_writes[-1] == iso(start + 8 * DAY)

    # The next run (the button: no deadline) goes on from the stored cursor.
    feed.stripe.lists.clear()
    feed.page_takes(0)
    resumed = await feed.sync(await feed.reload(connection["id"]))
    assert feed.stripe.windows[0] == (start + 7 * DAY, start + 8 * DAY)
    assert (resumed.imported, resumed.duplicates, resumed.deadline_reached) == (251, 1, False)
    assert feed.missing(history) == []
    assert len(feed.stored) == len(history)

  async def test_imports_a_history_larger_than_one_run_over_several_runs_losing_nothing(self, feed: Feed) -> None:
    # 12 000 transactions in 60 days: more than one run reads, and a week holds more than one window may, so the windows halve too.
    start = sec("2026-05-01T00:00:00Z")
    history = charges(12_000, start, start + 60 * DAY, "txn")
    feed.fast_ingest()
    feed.stripe.holds(*history)
    connection = await feed.connection("2026-05-02T00:00:00.000Z", connected_at="2026-05-01T00:00:00.000Z")
    run1 = await feed.sync(connection)
    stored_by_run1, windows, cursor = list(feed.stored), feed.stripe.windows, ms(feed.cursor_writes[-1])
    run2 = await feed.sync(await feed.reload(connection["id"]))

    assert (len(feed.stored), feed.missing(history)) == (12_000, [])
    assert run2.deadline_reached is False
    assert feed.cursor_writes[-1] == iso(self.NOW)
    # The first run stopped at its bound with the oldest part in, and said so; its cursor stands right after that part.
    assert run1.deadline_reached is True
    assert 8_000 < len(stored_by_run1) <= 10_000
    assert stored_by_run1 == [f"stripe_acct_1_{t.id}" for t in history[: len(stored_by_run1)]]
    assert history[len(stored_by_run1) - 1].created * 1000 < cursor <= history[len(stored_by_run1)].created * 1000
    # After the overlap, the cursor's first week held too many. Its listed part (the newest 1 000) began two days in: the next window ends
    # there, and that second is read whole.
    assert windows[:4] == [
      (start, start + DAY),
      (start + DAY, start + 8 * DAY),
      (start + DAY, start + 3 * DAY),
      (start + 3 * DAY, start + 3 * DAY + 1),
    ]

  async def test_reruns_the_same_window_without_a_duplicate_row(self, feed: Feed) -> None:
    # The cron's run and then the button from the same cursor: the same windows, the same stable ids, and the second stores nothing.
    start = self.FROM
    feed.stripe.holds(
      charge(id="txn_a", created=start + 2 * DAY),
      # Two refunds of the same amount on the same day, in different windows.
      refund("txn_r1", start + 8 * DAY - 60),
      refund("txn_r2", start + 8 * DAY + 60),
      payout(id="txn_po", created=start + 15 * DAY),
    )
    connection = await feed.connection(self.LATER)
    first = await feed.sync(dict(connection))
    windows, ids = feed.stripe.windows, feed.ingested_ids
    feed.stripe.lists.clear()
    feed.ingested.clear()
    again = await feed.sync(dict(connection))
    assert windows == self.WINDOWS
    assert feed.stripe.windows == windows
    assert feed.ingested_ids == ids
    # Five rows: the charge and its fee, both refunds, the payout.
    assert (first.imported, first.duplicates) == (5, 0)
    assert (again.imported, again.duplicates) == (0, 5)
    assert len(await feed.transactions()) == 5

  async def test_stops_between_pages_at_the_deadline_with_nothing_of_the_window_ingested(self, feed: Feed) -> None:
    # The listed pages are the newest part of the window: ingesting them and moving the cursor would skip the older ones for good. The
    # nightly run's end, before this connection's share: a pause.
    feed.stripe.holds(*charges(150, self.FROM + 6 * 3600, self.FROM + 18 * 3600, "txn"))
    feed.page_takes(30_001)
    summary = await feed.sync(await feed.connection(self.LATER), 30_000, fair_share=True)
    assert (summary.deadline_reached, summary.fetched, summary.imported) == (True, 0, 0)
    # Under a deadline each page is bounded, so the last one ends inside the run's limit.
    assert [options for _, options in feed.stripe.lists] == [BOUNDED]
    assert (feed.ingested, feed.writes) == ([], [])

  async def test_asks_for_the_next_page_after_the_last_id_and_ingests_all_pages(self, feed: Feed) -> None:
    history = charges(150, self.FROM + DAY, self.FROM + 2 * DAY, "txn")
    feed.fast_ingest()
    feed.stripe.holds(*history)
    summary = await feed.sync(await feed.connection(self.LATER))
    assert summary.fetched == 150
    assert "starting_after" not in feed.stripe.lists[0][0]
    [second] = [params for params, _ in feed.stripe.lists if "starting_after" in params]
    assert second == {
      "created": {"gte": self.FROM + DAY, "lt": self.FROM + 8 * DAY},
      "limit": 100,
      "expand": ["data.source"],
      "starting_after": feed.stripe.histories["acct_1"][99].id,
    }
    # No deadline (the button): the client's own timeout and retries.
    assert feed.stripe.lists[0][1] == OPTIONS

  async def test_fails_when_the_window_before_the_feed_start_holds_more_than_a_run_reads(self, feed: Feed) -> None:
    # That window cannot be halved (the cursor cannot record progress behind its seeded start), so no run would get through it: an error,
    # for us and on the connection, and no cursor moves.
    at = "2026-07-20T12:00:00.000Z"
    start = sec(at)
    feed.stripe.holds(*charges(10_050, start - 80 * DAY, start - DAY, "txn_old"))
    with pytest.raises(RuntimeError) as thrown:
      await feed.sync(await feed.connection(at, connected_at=at), BUDGET_MS)
    assert str(thrown.value) == STRIPE_HISTORY_TOO_LARGE_MESSAGE
    # Empty 1686 and no payout: the 90-day sweep, as one window, given up at its page cap without asking for more.
    assert feed.stripe.windows == [(start - 90 * DAY, start)]
    assert len(feed.stripe.lists) == 100
    assert (feed.ingested, feed.writes) == ([], [])
    [error] = feed.log.of("error", "stripe balance-transaction window that cannot be split holds more than one run reads")
    assert (error["companyId"], error["listed"]) == (str(feed.company), 10_000)
    # What the runner then stores on the connection promises no retry.
    assert failure_note("Stripe Connect", thrown.value) == FAILURE_NOTE


class TestNoSilentStall:
  """Shares, dense days and paused backfills (accounted#209 review)."""

  AT = "2026-07-20T12:00:00.000Z"
  """A first run three days after connecting, with an empty 1686: the sweep."""
  T = sec(AT)

  @pytest.fixture(autouse=True)
  def _clock(self, feed: Feed) -> None:
    feed.clock.set("2026-07-23T03:00:00.000Z")

  async def test_fails_at_its_own_share_when_a_first_run_cannot_get_past_its_sweep(self, feed: Feed) -> None:
    # 9 000 balance transactions in the sweep at 3 s a page: 270 s, more than any run gives one connection. A pause would keep it first in
    # the cron's order and hand it every night's run.
    feed.stripe.holds(*charges(9_000, self.T - 80 * DAY, self.T - DAY, "sweep"))
    feed.page_takes(3_000)
    started = feed.clock()
    with pytest.raises(RuntimeError, match=STRIPE_HISTORY_TOO_LARGE_MESSAGE):
      await feed.sync(await feed.connection(self.AT, connected_at=self.AT), BUDGET_MS, fair_share=True)
    # At its share, half the run, not the run's end.
    assert feed.clock() - started <= 123_000
    [error] = feed.log.of("error", "stripe balance-transaction sync does not fit its share of the run")
    assert error["shareMs"] == 120_000
    assert (feed.cursor_writes, feed.ingested) == ([], [])

  async def test_pauses_at_its_share_once_past_its_cursor(self, feed: Feed) -> None:
    # 30 000 transactions a month behind, 3 s a page: it gets on, and stops at its share rather than at the run's end.
    feed.fast_ingest()
    feed.stripe.holds(*charges(30_000, sec("2026-06-23T00:00:00Z"), sec("2026-07-23T00:00:00Z"), "old"))
    feed.page_takes(3_000)
    started = feed.clock()
    connection = await feed.connection("2026-06-23T00:00:00.000Z", connected_at="2026-06-01T00:00:00.000Z")
    summary = await feed.sync(connection, BUDGET_MS, fair_share=True)
    assert summary.deadline_reached is True
    assert feed.clock() - started <= 123_000
    assert ms(feed.cursor_writes[-1]) > ms("2026-06-23T00:00:00Z")

  async def test_the_nightly_runner_notes_the_one_that_does_not_fit_and_syncs_the_one_behind_it(self, feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch, "stripe")
    monkeypatch.setattr(capabilities, "has_capability", AsyncSpy(True))
    stamp = datetime.fromisoformat(self.AT)
    active = {"connected_at": stamp, "created_at": stamp, "transaction_sync_enabled": True}
    a = await connect_account(feed.session, feed.company, feed.user.id, stripe_account_id="acct_a", last_balance_txn_synced_at=stamp, **active)
    company_b = await insert_company(feed.session, feed.user.id, name="Bolag B AB")
    cursor_b = datetime.fromisoformat("2026-07-22T03:00:00.000Z")
    b = await connect_account(feed.session, company_b, feed.user.id, stripe_account_id="acct_b", last_balance_txn_synced_at=cursor_b, **active)
    feed.stripe.holds(*charges(9_000, self.T - 80 * DAY, self.T - DAY, "sweep"), account="acct_a")
    feed.stripe.holds(charge(id="txn_b", created=sec("2026-07-22T12:00:00Z")), account="acct_b")
    feed.page_takes(3_000)
    ctx = dataclasses.replace(cron_context(), log=feed.log)

    body = await run_webshop_order_cron(feed.session, ctx, jobs.transaction_cron_spec(), now=feed.clock)

    assert [(r["connectionId"], r["status"]) for r in body["results"]] == [(str(a), "error"), (str(b), "synced")]
    # The alert, and the status the panel shows under connection A.
    assert feed.log.of("error", "stripe order sync failed for connection")[0]["connectionId"] == str(a)
    assert (await feed.reload(a))["error_message"] == FAILURE_NOTE
    # Connection B got its turn in the same run, and its cursor moved.
    assert ms((await feed.reload(b))["last_balance_txn_synced_at"]) > ms("2026-07-22T03:00:00Z")

  async def test_does_not_count_the_24h_overlap_against_the_run_bound(self, feed: Feed) -> None:
    # A dense day before the cursor still lets the new rows in.
    feed.clock.set("2026-07-23T10:00:00.000Z")
    cursor = sec("2026-07-22T00:00:00Z")
    old = charges(9_800, cursor - DAY, cursor, "old")
    fresh = charges(100, cursor, sec("2026-07-23T09:00:00Z"), "new")
    feed.fast_ingest(*old)
    feed.stripe.holds(*old, *fresh)
    summary = await feed.sync(await feed.connection(iso(cursor)))
    assert feed.missing(fresh) == []
    assert (summary.imported, summary.deadline_reached) == (100, False)
    assert feed.cursor_writes[-1] == "2026-07-23T10:00:00.000Z"

  async def test_lists_a_burst_under_the_nightly_deadline_in_one_run(self, feed: Feed) -> None:
    # 1 500 payments in one minute on a quiet account, 2 s a page: each window ends where the listed part began.
    at = sec("2026-07-22T12:00:00Z")
    burst = charges(1_500, at, at + 60, "burst")
    quiet = charges(20, sec("2026-07-15T00:00:00Z"), sec("2026-07-23T02:00:00Z"), "quiet")
    feed.fast_ingest()
    feed.stripe.holds(*burst, *quiet)
    feed.page_takes(2_000)
    summary = await feed.sync(await feed.connection("2026-07-22T03:00:00.000Z"), BUDGET_MS, fair_share=True)
    assert feed.missing(burst) == []
    assert summary.deadline_reached is False
    assert feed.cursor_writes[-1] == "2026-07-23T03:00:00.000Z"
    assert len(feed.stripe.lists) <= 32

  async def test_reads_a_burst_inside_one_second_as_a_window_of_its_own(self, feed: Feed) -> None:
    feed.clock.set("2026-07-23T10:00:00.000Z")
    start = CONNECTED
    at = start + 3 * DAY
    burst = [charge(id=f"burst_{i:05d}", created=at, fee=0) for i in range(2_500)]
    feed.fast_ingest()
    feed.stripe.holds(*burst, *charges(50, start, start + 20 * DAY, "other"))
    await feed.sync(await feed.connection("2026-07-02T00:00:00.000Z"))
    assert len(feed.stored) == 2_550
    assert len([p for p, _ in feed.stripe.lists if p["created"] == {"gte": at, "lt": at + 1}]) == 25
    assert len(feed.stripe.lists) < 50

  async def test_resumes_a_backfill_paused_at_the_run_bound_from_its_cursor(self, feed: Feed, chart_sync: AsyncSpy) -> None:
    # A backfill to 1 January for 300 payments a day, paid out daily at 03:00: resumed, not read as a new start.
    feed.clock.set("2026-07-23T10:00:00.000Z")
    backfill, start = "2025-12-31T23:00:00.000Z", sec("2025-11-01T00:00:00Z")

    def daily(params: dict[str, Any]) -> list[int]:
      last = (params["created"]["lt"] - 3 * 3600) // DAY * DAY + 3 * 3600
      return [last - i * DAY for i in range(100)]

    feed.stripe.payouts = daily
    feed.fast_ingest()
    feed.stripe.holds(*charges(300 * 134, start, start + 134 * DAY, "pay"))
    connection = await feed.connection(backfill)
    assert (await feed.sync(connection)).deadline_reached is True
    # The start it read the open balance of is recorded once the cursor is past it.
    assert [iso(w["balance_txn_feed_start"].timestamp()) for w in feed.writes if "balance_txn_feed_start" in w] == [backfill]
    cursor = feed.cursor_writes[-1]
    assert ms(cursor) < ms(CONNECTED_AT)

    chart_sync.calls.clear()
    feed.stripe.payout_calls.clear()
    feed.stripe.lists.clear()
    await feed.sync(await feed.reload(connection["id"]))
    # A later run: from its cursor less the overlap, no new sweep, no new setup.
    assert feed.stripe.windows[0][0] == sec(cursor) - DAY
    assert (feed.stripe.payout_calls, chart_sync.calls) == ([], [])

  async def test_lists_no_payouts_once_the_deadline_has_passed_and_bounds_the_call_under_a_live_one(self, feed: Feed) -> None:
    connection = await feed.connection(self.AT, connected_at=self.AT)
    assert (await feed.sync(connection, -1)).deadline_reached is True
    assert (feed.stripe.payout_calls, feed.stripe.lists) == ([], [])
    await feed.sync(connection, BUDGET_MS)
    assert feed.stripe.payout_calls == [({"created": {"lt": self.T}, "limit": 100}, BOUNDED)]

  async def test_reads_the_24h_overlap_as_one_window(self, feed: Feed) -> None:
    # 200 payments a day, and a billing run of 4 000 in one hour that tonight's 24h overlap reads again, at 2 s a page: 44 pages, 88 s.
    cursor = sec("2026-07-22T03:00:00Z")
    day = charges(400, cursor - DAY, cursor + DAY - 3600, "day")
    billing = charges(4_000, cursor - 15 * 3600, cursor - 14 * 3600, "bill")
    feed.fast_ingest(*(txn for txn in [*day, *billing] if txn.created < cursor))
    feed.stripe.holds(*day, *billing)
    feed.page_takes(2_000)
    summary = await feed.sync(await feed.connection(iso(cursor)), BUDGET_MS, fair_share=True)
    # Caught up in one run.
    assert summary.deadline_reached is False
    assert feed.cursor_writes[-1] == "2026-07-23T03:00:00.000Z"
    assert feed.missing(day) == []
    assert feed.stripe.windows[0] == (cursor - DAY, cursor)

  async def test_re_reads_an_overlap_larger_than_one_window_only_in_part(self, feed: Feed) -> None:
    # 10 500 payments in the day before the cursor, 300 a day after it, at 1 s a page: failing on a re-read of what the cursor has passed
    # would stop the feed for good.
    cursor = sec("2026-07-22T00:00:00Z")
    old = charges(10_500, cursor - DAY + 3600, cursor - 3 * 3600, "old")
    fresh = charges(600, cursor, cursor + 2 * DAY, "new")
    feed.fast_ingest(*old)
    feed.stripe.holds(*old, *fresh)
    feed.page_takes(1_000)
    started = feed.clock()
    summary = await feed.sync(await feed.connection(iso(cursor)), BUDGET_MS, fair_share=True)
    assert feed.missing(txn for txn in fresh if txn.created * 1000 < started) == []
    assert summary.deadline_reached is False
    assert feed.cursor_writes[-1] == "2026-07-23T03:00:00.000Z"
    assert feed.log.of("error") == []
    assert len(feed.log.of("warning", "stripe balance-transaction overlap too large to re-read whole; its older part is skipped")) == 1

  async def test_fails_at_its_share_when_a_first_run_gets_nowhere_before_its_first_row(self, feed: Feed) -> None:
    # A backfill whose months after the start are empty, then one second holding 9 000 payments: at 2 s a page that second takes 180 s.
    # Before its first row a first run's cursor cannot move, so a pause would come back every night with nothing to show.
    at = sec("2026-06-01T10:00:00Z")
    feed.stripe.holds(*(charge(id=f"x_{i:05d}", created=at, fee=0) for i in range(9_000)))
    feed.page_takes(2_000)
    started = feed.clock()
    with pytest.raises(RuntimeError, match=STRIPE_HISTORY_TOO_LARGE_MESSAGE):
      await feed.sync(await feed.connection("2025-12-31T23:00:00.000Z"), BUDGET_MS, fair_share=True)
    assert len(feed.log.of("error")) == 1
    assert feed.clock() - started <= 122_000
    assert feed.cursor_writes == []

  async def test_a_sweep_ingested_only_in_part_is_no_progress(self, feed: Feed) -> None:
    # Rows before the feed start move no cursor: the next run would list and ingest the same sweep again.
    feed.fast_ingest()
    feed.ingest_takes_ms = 30_000
    feed.stripe.holds(*charges(1_000, self.T - 80 * DAY, self.T - DAY, "sweep"))
    with pytest.raises(RuntimeError, match=STRIPE_HISTORY_TOO_LARGE_MESSAGE):
      await feed.sync(await feed.connection(self.AT, connected_at=self.AT), BUDGET_MS, fair_share=True)
    assert (len(feed.ingested), feed.writes) == (4, [])

  async def test_gives_the_button_and_a_backfill_their_whole_budget(self, feed: Feed) -> None:
    # The share is the nightly runner's, where other connections wait: a 140 s sweep is not cut at 120 s.
    feed.fast_ingest()
    feed.stripe.holds(*charges(7_000, self.T - 80 * DAY, self.T - DAY, "sweep"))
    feed.page_takes(2_000)
    started = feed.clock()
    summary = await feed.sync(await feed.connection(self.AT, connected_at=self.AT), BUDGET_MS)
    assert (summary.deadline_reached, summary.fetched) == (False, 7_000)
    assert feed.clock() - started > 120_000


class TestAFeedThatFallsBehindSaysSo:
  """2 000 a day at 3 s a page."""

  WARNING = "stripe balance-transaction feed is falling behind"
  ERROR = "stripe balance-transaction feed has fallen more than a week behind"

  @pytest.fixture(autouse=True)
  def _clock(self, feed: Feed) -> None:
    feed.clock.set("2026-07-23T03:00:00.000Z")
    feed.fast_ingest()
    feed.page_takes(3_000)

  async def run_behind(self, feed: Feed, days_behind: int, written_at: str) -> None:
    """One nightly run with the cursor `days_behind` back and the row last written at `written_at`."""
    now = feed.clock() // 1000
    cursor = now - days_behind * DAY
    feed.stripe.holds(*charges(2_000 * (days_behind + 1), cursor - DAY, now, "pay"))
    connection = {**await feed.connection(iso(cursor)), "updated_at": written_at}
    assert (await feed.sync(connection, BUDGET_MS, fair_share=True)).deadline_reached is True

  async def test_warns_past_48_hours_behind(self, feed: Feed) -> None:
    await self.run_behind(feed, 3, "2026-07-22T03:00:00.000Z")
    assert len(feed.log.of("warning", self.WARNING)) == 1
    assert feed.log.of("error") == []

  async def test_errs_on_the_run_that_takes_it_past_a_week(self, feed: Feed) -> None:
    # The previous run, a day ago, left it at most a week behind.
    await self.run_behind(feed, 8, "2026-07-22T03:00:00.000Z")
    assert len(feed.log.of("error")) == len(feed.log.of("error", self.ERROR)) == 1

  async def test_errs_once_only(self, feed: Feed) -> None:
    # The run after it, already more than a week behind when it was last written: a warning only.
    await self.run_behind(feed, 8, "2026-07-23T02:00:00.000Z")
    assert feed.log.of("error") == []
    assert len(feed.log.of("warning", self.WARNING)) == 1

  async def test_errs_on_the_crossing_run_also_when_the_run_before_ended_just_under_a_week_behind(self, feed: Feed) -> None:
    # The run before measured its lag at its start; its last write came 110 s later. One run budget of slack still counts it as under.
    await self.run_behind(feed, 8, "2026-07-22T03:01:50.000Z")
    assert len(feed.log.of("error")) == 1

  async def test_reports_no_lag_for_a_first_run(self, feed: Feed) -> None:
    # A backfill to 1 June (before the connection moment) of 4 000 a day: it pauses at its share having moved less than a day, and catches
    # up on the later runs.
    cursor = sec("2026-06-01T00:00:00Z")
    feed.stripe.holds(*charges(40_000, cursor, cursor + 10 * DAY, "pay"))
    assert (await feed.sync(await feed.connection(iso(cursor)), BUDGET_MS, fair_share=True)).deadline_reached is True
    assert feed.log.of("warning", self.WARNING) == []
    assert feed.log.of("error") == []


class TestRevokedAndFailed:
  async def test_marks_a_connection_revoked_upstream_as_revoked_and_audits_it(self, feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    # The nightly feed is the only sync that runs: if it only reported the revocation, the connection would stay "active" for good.
    events: list[CoreEvent] = []

    async def emit(event: CoreEvent, *, session: AsyncSession | None) -> None:
      assert session is feed.session
      events.append(event)

    monkeypatch.setattr(event_bus, "emit", emit)
    feed.stripe.list_error = permission_error()
    connection = await feed.connection()
    summary = await feed.sync(connection)
    assert (summary.revoked, summary.fetched, feed.ingested) == (True, 0, [])
    stored = await feed.reload(connection["id"])
    assert (stored["status"], stored["error_message"]) == ("revoked", "Åtkomsten återkallades hos Stripe.")
    assert stored["disconnected_at"] is not None
    assert len(feed.writes) == 1
    [event] = events
    assert event.type == "stripe.disconnected"
    assert event.payload == StripeDisconnected(
      connection_id=connection["id"], stripe_account_id="acct_1", reason="revoked_upstream", user_id=str(feed.user.id), company_id=str(feed.company)
    )

  async def test_still_marks_the_connection_revoked_when_the_audit_event_fails(self, feed: Feed) -> None:
    called: list[Any] = []

    def failing(payload: Any, _session: Any) -> None:
      called.append(payload)
      raise RuntimeError("audit down")

    unsubscribe = event_bus.on("stripe.disconnected", failing)
    error = RuntimeError("gone")
    error.code = "account_invalid"  # type: ignore[attr-defined]
    feed.stripe.list_error = error
    connection = await feed.connection()
    try:
      assert (await feed.sync(connection)).revoked is True
    finally:
      unsubscribe()
    assert len(called) == 1
    assert (await feed.reload(connection["id"]))["status"] == "revoked"

  async def test_leaves_the_connection_alone_on_an_error_that_is_not_a_revocation(self, feed: Feed) -> None:
    feed.stripe.list_error = RuntimeError("Invalid API Key provided")
    connection = await feed.connection()
    with pytest.raises(RuntimeError, match="Invalid API Key provided"):
      await feed.sync(connection)
    assert feed.writes == []
    assert (await feed.reload(connection["id"]))["status"] == "active"

  async def test_does_nothing_for_a_non_active_connection(self, feed: Feed) -> None:
    feed.stripe.holds(charge())
    summary = await feed.sync(await feed.connection(status="revoked"))
    assert summary.fetched == 0
    assert (feed.stripe.lists, feed.stripe.payout_calls, feed.writes) == ([], [], [])

  async def test_a_stripe_call_that_hangs_ends_at_its_bound_under_a_deadline(self, feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    # The Python SDK has no per-request timeout: the bound the TS passed as `timeout` is call_stripe's.
    monkeypatch.setattr(transaction_sync, "_DEADLINE_ATTEMPT_SECONDS", 0.05)
    feed.stripe.on_page = lambda: time.sleep(1)
    with pytest.raises(TimeoutError):
      await feed.sync(await feed.connection("2026-07-20T00:00:00.000Z"), BUDGET_MS)
