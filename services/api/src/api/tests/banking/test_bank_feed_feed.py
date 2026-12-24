"""Port of src/lib/bank-feed/__tests__/feed.test.ts (45): the Open Payments runner (api.transactions.bank_feed_feed).

As in the TS the account sync, the party, the ingest route, the two persist writes, the sweep and the event bus are
replaced. The rest is real: the connection, membership, transaction, SIE import and books' start reads, the lease (read back
where the TS asserted on its mock's calls) and the rows announced."""

import inspect
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_transaction, replica, set_role
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.banking.test_enable_banking_trigger_sync import Bus
from api.tests.fixtures.pg import insert_user
from api.transactions import (
  announce_synced,
  bank_feed_feed,
  bank_feed_lease,
  bank_feed_party,
  bank_feed_sync,
  bank_sync,
  bank_sync_failure,
  ingest_route,
  post_sync_sweep,
)
from api.transactions.bank_feed_errors import BankFeedRefusedError, BankThrottledError, ConsentOverError, ProviderUnavailableError, RateLimitedError
from api.transactions.bank_feed_feed import (
  CONSENT_EXPIRED_MESSAGE,
  DEFAULT_BANK_HISTORY_LIMITS,
  DEFAULT_TRANSACTION_HISTORY_MAX_DAYS,
  EXTENDED_HISTORY_MARGIN_DAYS,
  READ_AUTHENTICATION_REFUSED_MESSAGE,
  SYNC_FAILED_MESSAGE,
  UNATTENDED_MAX_LOOKBACK_DAYS,
  bank_history_limits,
  consent_refused_message,
  extended_history_window_open,
  incremental_window,
  initial_window,
  run_open_payments_sync,
  should_ask_for_enrichment,
)
from api.transactions.bank_feed_lease import RATE_LIMIT_COOLDOWN_MS
from api.transactions.bank_sync import BankSyncResultObsoleteError
from api.transactions.trigger_sync_contract import SYNC_COOLDOWN_MS, iso_ms, rate_limit_hold_until
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = datetime(2026, 10, 12, 10, 0, tzinfo=UTC).timestamp() * 1000
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
PRESENT = {"personalNumber": None, "ipAddress": "203.0.113.1", "userAgent": "UA"}
"""The person at the screen, as the route forwards them: the bank serves the extended history to them only."""
UNATTENDED = {"personalNumber": None, "ipAddress": None, "userAgent": None}
CRON: dict[str, Any] = {"trigger": "cron", "unattended": True}
PARTY: dict[str, Any] = {
  "orgNumber": "5595386219",
  "accountContext": "corporate",
  "bic": "SWEDSESS",
  "personalNumber": None,
  "psuIpAddress": None,
  "psuUserAgent": None,
  "affiliatedAspspId": None,
}
SEK_1930 = {"currency": "SEK", "enabled": True, "ledger_account": "1930"}
FIRST_IMPORT: dict[str, Any] = {"initial_sync_completed_at": None, "last_synced_at": None, "consent_attempt": {"selection": {"extended_history_days": 760}}}


class Connect:
  """An adapter whose bank details say how far back the bank serves; `details` an exception is a bank that does not answer."""

  def __init__(self, max_days: int | None = None, window: int | None = None, *, error: Exception | None = None) -> None:
    self.details = {"bic": "SWEDSESS", "transactionHistoryMaxDays": max_days, "extendedTransactionHistoryAvailableWindowMinutes": window}
    self.error = error
    self.asked: list[tuple[str, str]] = []

  async def get_bank_details(self, company_id: str, bic: str) -> dict[str, Any]:
    self.asked.append((company_id, bic))
    if self.error:
      raise self.error
    return self.details


NO_DETAILS: Any = object()


def read(ids: list[str] | None = None, **fields: Any) -> dict[str, Any]:
  """One account's answer."""
  return {
    "imported": len(ids or []),
    "duplicates": 0,
    "errors": 0,
    "transactionIds": ids or [],
    "returnedMinBookingDate": "2026-10-05",
    "returnedMaxBookingDate": "2026-10-11",
    "requestedFromDate": "2026-10-03",
    "historyNarrowed": False,
    "truncated": False,
    **fields,
  }


def matches(result: dict[str, Any], **expected: Any) -> bool:
  assert {key: result.get(key) for key in expected} == expected
  return True


type Answer = dict[str, Any] | Exception | Callable[[dict[str, Any]], Any]


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user, self.monkeypatch = session, company, user.id, monkeypatch
    self.id = str(uuid4())
    self.log = RecordingLog()
    self.bus = Bus()
    self.answers: list[Answer] = []
    """The account syncs' answers in turn; past them every account answers `default`."""
    self.default: dict[str, Any] = {}
    self.reads: list[dict[str, Any]] = []
    self.party = AsyncSpy({"ok": True, "source": None, "party": PARTY})
    self.route = AsyncSpy({"ledgerAccount": "1930", "token": "t"})
    self.persist_result = AsyncSpy()
    self.persist_failure = AsyncSpy(True)
    self.real_persist_failure = bank_sync_failure.persist_bank_sync_failure
    self.persist_route = AsyncSpy()
    self.sweeps: list[dict[str, Any]] = []
    self.stored: list[str] = []

    async def sweep(_session: AsyncSession, **kwargs: Any) -> int:
      self.sweeps.append(kwargs)
      return 0

    monkeypatch.setattr(bank_feed_sync, "sync_open_payments_account", self._sync_account)
    monkeypatch.setattr(bank_feed_party, "build_bank_feed_party", self.party)
    monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route", self.route)
    monkeypatch.setattr(bank_sync, "persist_bank_sync_result", self.persist_result)
    monkeypatch.setattr(bank_sync, "persist_bank_route_needs_configuration", self.persist_route)
    monkeypatch.setattr(bank_sync_failure, "persist_bank_sync_failure", self.persist_failure)
    monkeypatch.setattr(post_sync_sweep, "sweep_after_overlapping_sync", sweep)
    monkeypatch.setattr(bank_feed_feed, "event_bus", self.bus)
    monkeypatch.setattr(announce_synced, "event_bus", self.bus)

  async def _sync_account(self, _session: AsyncSession, input_: dict[str, Any]) -> dict[str, Any]:
    self.reads.append(input_)
    answer = self.answers.pop(0) if self.answers else self.default
    if isinstance(answer, Exception):
      raise answer
    result = answer(input_) if callable(answer) else answer
    return await result if inspect.isawaitable(result) else result

  async def tx(self, count: int = 1, **columns: Any) -> list[str]:
    return [str(await insert_transaction(self.session, self.company, self.user, **columns)) for _ in range(count)]

  async def connection(self, **overrides: Any) -> None:
    """The TS's row(): active, last synced two days ago, a free lease, made ten minutes ago."""
    row: dict[str, Any] = {
      "id": self.id,
      "company_id": self.company,
      "user_id": self.user,
      "provider": "open_payments",
      "aggregator": "open_payments",
      "bank_name": "Swedbank",
      "session_id": "consent-1",
      "status": "active",
      "bic": "SWEDSESS",
      "psu_type": "business",
      "accounts_data": [{"uid": "A", **SEK_1930}],
      "last_synced_at": NOW - 2 * DAY,
      "last_enriched_at": None,
      "initial_sync_completed_at": "2026-09-01T00:00:00Z",
      "sync_lease_until": 0,
      "created_at": NOW - 10 * MINUTE,
      "consent_attempt": None,
      **overrides,
    }
    stamps = ("last_synced_at", "last_enriched_at", "initial_sync_completed_at", "sync_lease_until", "created_at")
    row.update({k: iso_ms(row[k]) if isinstance(row[k], int | float) else row[k] for k in stamps})
    row.update({k: None if row[k] is None else json.dumps(row[k]) for k in ("accounts_data", "consent_attempt")})
    casts = {**dict.fromkeys(stamps, "timestamptz"), "accounts_data": "jsonb", "consent_attempt": "jsonb"}
    values = ", ".join(f"CAST(CAST(:{k} AS text) AS {casts[k]})" if k in casts else f":{k}" for k in row)
    async with replica(self.session):
      await self.session.execute(text("DELETE FROM bank_connections WHERE id = :id"), {"id": self.id})
      await self.session.execute(text(f"INSERT INTO bank_connections ({', '.join(row)}) VALUES ({values})"), row)

  async def _stamp(self, column: str) -> float | None:
    value = (await self.session.execute(text(f"SELECT {column} FROM bank_connections WHERE id = :id"), {"id": self.id})).scalar_one()
    return None if value is None else value.timestamp() * 1000

  async def lease(self) -> float | None:
    return await self._stamp("sync_lease_until")

  async def enriched_at(self) -> float | None:
    return await self._stamp("last_enriched_at")

  async def sie_import(self) -> None:
    await self.session.execute(
      text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, fiscal_year_end)
              VALUES (:c, :u, 'a.se', 'hash', 4, 'completed', '2026-01-01', '2026-12-31')"""),
      {"c": self.company, "u": self.user},
    )

  async def books(self, period_start: str, imported: str | None = None) -> None:
    """A fiscal period, and an imported verifikat dated `imported`."""
    async with replica(self.session):
      period = (
        await self.session.execute(
          text("""INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end)
                  VALUES (:u, :c, 'År', :s, :e) RETURNING id"""),
          {"u": self.user, "c": self.company, "s": date.fromisoformat(period_start), "e": date(int(period_start[:4]), 12, 31)},
        )
      ).scalar_one()
      if imported:
        await self.session.execute(
          text("""INSERT INTO journal_entries (company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, voucher_number, created_at)
                  VALUES (:c, :u, :p, :d, 'Importerad', 'posted', 'import', 1, '2026-10-01T08:00:00Z')"""),
          {"u": self.user, "c": self.company, "p": period, "d": date.fromisoformat(imported)},
        )

  async def run(self, **extra: Any) -> dict[str, Any]:
    return await run_open_payments_sync(
      self.session,
      {
        "companyId": str(self.company),
        "userId": str(self.user),
        "connectionId": self.id,
        "log": self.log,
        "connect": NO_DETAILS,
        "now": NOW,
        **extra,
      },
    )

  def uids(self) -> list[str]:
    return [r["account"]["uid"] for r in self.reads]

  def from_of(self, uid: str) -> str:
    return next(r["fromDate"] for r in self.reads if r["account"]["uid"] == uid)

  def announced(self) -> list[list[str]]:
    return [[t["id"] for t in e["transactions"]] for e in self.bus.of("transaction.synced")]

  def failure_event(self) -> dict[str, Any]:
    return self.bus.of("bank_connection.sync_failed")[-1]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user, monkeypatch)
  world.stored = await world.tx(2)
  world.default = read(world.stored, duplicates=1)
  await world.connection()
  return world


@pytest_asyncio.fixture
async def clock(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, float]]:
  """Date.now(), stopped at `now` once a case moves it."""
  state: dict[str, float] = {}
  monkeypatch.setattr(bank_feed_feed, "_wall_ms", lambda: state.get("now", time.time() * 1000))
  yield state


def past_deadline(clock: dict[str, float], deadline: float, answer: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
  """The account read used up the budget."""

  def respond(_input: dict[str, Any]) -> dict[str, Any]:
    clock["now"] = deadline + 1
    return answer

  return respond


def soon() -> float:
  return time.time() * 1000 + 60_000


class TestWindows:
  def test_asks_incrementally_for_the_gap_since_the_last_sync_plus_a_day_between_a_week_and_what_the_bank_serves(self) -> None:
    def synced(days: int) -> dict[str, Any]:
      return {"last_synced_at": iso_ms(NOW - days * DAY)}

    assert incremental_window(synced(2), NOW) == ("2026-10-05", "2026-10-12", 7)
    assert incremental_window(synced(20), NOW).lookback_days == 21
    assert incremental_window(synced(400), NOW).lookback_days == 88
    assert incremental_window(synced(400), NOW, 30).lookback_days == 30
    assert incremental_window(synced(2), NOW, 5).lookback_days == 5
    assert incremental_window({"last_synced_at": None}, NOW).lookback_days == 7
    assert DEFAULT_TRANSACTION_HISTORY_MAX_DAYS == 88

  def test_reads_the_extended_history_window_from_the_rows_age_against_the_banks_minutes_open_when_the_age_is_unknown(self) -> None:
    assert extended_history_window_open({"created_at": iso_ms(NOW - 59 * MINUTE)}, 60, NOW) is True
    assert extended_history_window_open({"created_at": iso_ms(NOW - 61 * MINUTE)}, 60, NOW) is False
    assert extended_history_window_open({"created_at": iso_ms(NOW - 61 * MINUTE)}, 120, NOW) is True
    assert extended_history_window_open({"created_at": None}, 60, NOW) is True

  @pytest.mark.asyncio
  async def test_takes_the_banks_limits_from_the_adapters_cached_details_and_falls_back_to_the_defaults(self) -> None:
    assert await bank_history_limits(Connect(30, 15), "co-1", "SWEDSESS") == (30, 15)
    for unsaid in (Connect(), Connect(error=RuntimeError("down")), NO_DETAILS):
      assert await bank_history_limits(unsaid, "co-1", "SWEDSESS") == DEFAULT_BANK_HISTORY_LIMITS

  def test_asks_the_first_import_from_the_later_of_the_extended_window_and_the_enable_banking_history_minus_a_week(self) -> None:
    assert initial_window(extended_history_days=760, last_booked_date=None, now=NOW).from_date == "2024-09-12"
    assert initial_window(extended_history_days=None, last_booked_date=None, now=NOW).from_date == "2025-10-12"
    assert initial_window(extended_history_days=760, last_booked_date="2026-10-01", now=NOW) == ("2026-09-24", "2026-10-12", 18)
    assert initial_window(extended_history_days=88, last_booked_date="2024-01-01", now=NOW).from_date == "2026-07-16"


@pytest.mark.asyncio
class TestBankHistoryLimitsLansforsakringar:
  async def test_never_lets_an_ordinary_read_past_89_days_even_when_the_bank_details_list_more(self) -> None:
    limits = await bank_history_limits(Connect(180, 60), "co-1", "ELLFSESS")
    assert limits.max_days == UNATTENDED_MAX_LOOKBACK_DAYS < 90
    # Swedbank lists 88, under the cap: unchanged.
    assert (await bank_history_limits(Connect(88, 60), "co-1", "SWEDSESS")).max_days == 88
    # A connection last read 150 days ago asks for 89 days, not 151.
    assert incremental_window({"last_synced_at": iso_ms(NOW - 150 * DAY)}, NOW, limits.max_days).lookback_days == 89

  async def test_closes_the_extended_window_after_20_minutes_whatever_the_details_or_the_default_say(self) -> None:
    for connect in (Connect(180, 60), Connect(180, None), Connect(error=RuntimeError("down"))):
      assert (await bank_history_limits(connect, "co-1", "ELLFSESS")).extended_window_minutes == 20
    # A shorter window the bank lists stands.
    assert (await bank_history_limits(Connect(180, 10), "co-1", "ellfsess")).extended_window_minutes == 10
    # Swedbank keeps its hour.
    assert (await bank_history_limits(Connect(88, 60), "co-1", "SWEDSESS")).extended_window_minutes == 60
    # 25 minutes after the consent: the first import asks for the ordinary window.
    assert extended_history_window_open({"created_at": iso_ms(NOW - 25 * MINUTE)}, 20, NOW) is False
    assert extended_history_window_open({"created_at": iso_ms(NOW - 15 * MINUTE)}, 20, NOW) is True

  async def test_keeps_the_first_import_three_days_off_the_extended_edge_the_bank_lists(self, world: World) -> None:
    await world.connection(**{**FIRST_IMPORT, "consent_attempt": {"selection": {"extended_history_days": 395}}}, bic="ELLFSESS", created_at=NOW - 5 * MINUTE)
    result = await world.run(trigger="initial", signer=PRESENT, connect=Connect(180, 60))
    assert matches(result, ok=True, history_window="extended")
    assert EXTENDED_HISTORY_MARGIN_DAYS == 3
    assert world.reads[0]["fromDate"] == iso_ms(NOW - 392 * DAY)[:10]


@pytest.mark.asyncio
class TestRunOpenPaymentsSync:
  async def test_answers_not_found_for_a_row_it_does_not_know_before_asking_for_the_connector(self, world: World) -> None:
    unknown = str(uuid4())
    assert await world.run(connectionId=unknown, connect=None) == {"ok": False, "code": "NOT_FOUND", "connection_id": unknown}

  async def test_refuses_a_row_that_is_not_active_and_a_row_without_enabled_accounts(self, world: World) -> None:
    await world.connection(status="pending_selection")
    assert matches(await world.run(), ok=False, code="BANK_SYNC_NOT_ACTIVE", status="pending_selection")
    await world.connection(accounts_data=[{"uid": "A", "currency": "SEK", "enabled": False}])
    assert matches(await world.run(), ok=False, code="BANK_SYNC_NO_ACCOUNTS")

  async def test_asks_an_unattended_sync_for_the_enrichment_facts_stamps_the_latest_time_and_reports_the_windows_enrichment(self, world: World) -> None:
    await world.connection(last_enriched_at="2026-10-11T04:05:00+00:00", accounts_data=[{"uid": "A", **SEK_1930}, {"uid": "B", **SEK_1930}])
    world.answers = [
      read(duplicates=3, enrichedUpdated=2, enrichment={"lastEnrichedAt": "2026-10-12T04:05:00Z", "windowEnriched": True}),
      read(duplicates=1, enrichedUpdated=1, enrichment={"lastEnrichedAt": "2026-10-12T04:09:00Z", "windowEnriched": False}),
    ]
    assert matches(await world.run(**CRON), ok=True, duplicates=4, enriched_updated=3, window_enriched=False)
    assert [r["includeEnrichment"] for r in world.reads] == [True, True]
    assert await world.enriched_at() == datetime(2026, 10, 12, 4, 9, tzinfo=UTC).timestamp() * 1000
    [(message, meta)] = world.log.calls["info"]
    assert message == "open payments sync completed"
    assert matches(meta, enrichedUpdated=3, windowEnriched=False, lastEnrichedAt="2026-10-12T04:09:00Z")

  async def test_does_not_ask_for_the_enrichment_facts_when_todays_stamp_is_on_the_connection_nor_on_a_sync_a_person_triggered(self, world: World) -> None:
    await world.connection(last_enriched_at="2026-10-12T03:00:00+00:00")
    assert matches(await world.run(**CRON), ok=True, window_enriched=None)
    assert "includeEnrichment" not in world.reads[0]
    assert await world.enriched_at() == datetime(2026, 10, 12, 3, tzinfo=UTC).timestamp() * 1000

    await world.connection()
    assert matches(await world.run(trigger="manual"), ok=True)
    assert "includeEnrichment" not in world.reads[1]

    # The rule on its own: missing or older than today's UTC date asks; today's does not; a person never.
    yesterday = "2026-10-11T14:40:00+00:00"
    for enriched, synced, unattended, asks in (
      (None, yesterday, True, True),
      (None, None, True, True),
      ("2026-10-11T23:59:59+00:00", yesterday, True, True),
      ("2026-10-12T00:00:01+00:00", yesterday, True, False),
      ("2026-10-12T02:00:00+02:00", yesterday, True, False),
      (None, yesterday, False, False),
      # Only the first sync of the UTC day asks: a bank that never stamps (Swedbank) is asked once a day, not on every run.
      (None, "2026-10-12T02:40:00+00:00", True, False),
      ("2026-10-10T04:00:00+00:00", "2026-10-12T00:00:00+00:00", True, False),
      (None, "2026-10-11T23:59:59+00:00", True, True),
    ):
      assert should_ask_for_enrichment({"last_enriched_at": enriched, "last_synced_at": synced}, unattended, NOW) is asks

  async def test_reads_every_enabled_account_through_the_route_persists_emits_and_answers_the_window(self, world: World) -> None:
    await set_role(world.session, world.company, world.user, "member")
    owner = await insert_user(world.session)
    await world.connection(user_id=owner)
    result = await world.run(trigger="manual", signer=PRESENT)
    synced_at = result.pop("last_synced_at")
    assert isinstance(synced_at, str)
    assert result == {
      "ok": True,
      "connection_id": world.id,
      "bank": "Swedbank",
      "imported": 2,
      "duplicates": 1,
      "from_date": "2026-10-05",
      "to_date": "2026-10-12",
      "enriched_updated": 0,
      "window_enriched": None,
    }
    # No enrichment reported: the connection's last_enriched_at is left alone.
    assert await world.enriched_at() is None
    assert await world.lease() == NOW + SYNC_COOLDOWN_MS
    # The PSU is the connection's owner, whoever pressed Synka nu.
    assert matches(world.party.last[1], bic="SWEDSESS", affiliatedAspspId=None, psuType="business", userId=str(owner), signer=PRESENT)
    # The bank reaches the account sync, which reads Nordea's card holds by it (crm#2076).
    assert matches(world.reads[0], connectionId=world.id, fromDate="2026-10-05", toDate="2026-10-12", options={}, bankName="Swedbank")
    assert matches(world.persist_result.last[1], connectionId=world.id, sessionId="consent-1", completedAt=synced_at, initialSync=None)
    assert world.announced() == [world.stored]

  async def test_an_enable_banking_row_is_not_found(self, world: World) -> None:
    """The TS asserted the aggregator filter on the read."""
    await world.connection(aggregator="enable_banking", provider="swedbank-se")
    assert matches(await world.run(), ok=False, code="NOT_FOUND")

  async def test_announces_a_first_import_of_thousands_of_rows_in_chunked_reads_and_logs_a_failed_read(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    many = [
      str(i)
      for i in (
        await world.session.execute(
          text("""INSERT INTO transactions (user_id, company_id, date, description, amount, currency)
                  SELECT :u, :c, '2026-10-05', 'Köp ' || n, -100, 'SEK' FROM generate_series(1, 1500) n RETURNING id"""),
          {"u": world.user, "c": world.company},
        )
      ).scalars()
    ]
    chunks: list[int] = []
    execute = world.session.execute

    async def counted(statement: Any, params: Any = None, **kwargs: Any) -> Any:
      if isinstance(params, dict) and "ids" in params:
        chunks.append(len(params["ids"]))
      return await execute(statement, params, **kwargs)

    monkeypatch.setattr(world.session, "execute", counted)
    world.default = read(many)
    assert matches(await world.run(trigger="manual", signer=PRESENT), ok=True, imported=1500)
    assert chunks == [200] * 7 + [100]
    [announced] = world.announced()
    assert sorted(announced) == sorted(many)

    # The rows are stored and the sync persisted: the sync still answers ok.
    world.bus.events.clear()
    world.default = read(["not-a-uuid"], imported=1500)
    await world.connection()
    assert matches(await world.run(trigger="manual", signer=PRESENT), ok=True, imported=1500)
    assert world.announced() == []
    [(message, meta)] = world.log.calls["error"]
    assert "not announced" in message
    assert matches(meta, connectionId=world.id, rows=1)

  async def test_gives_a_never_synced_connection_the_extended_window_no_cooldown_and_records_the_first_import(self, world: World) -> None:
    await world.connection(**{**FIRST_IMPORT, "last_synced_at": NOW - MINUTE})
    await set_role(world.session, world.company, world.user, "viewer")
    # The history the connection took over from Enable Banking.
    await world.tx(bank_connection_id=UUID(world.id), tx_date=date(2026, 10, 1), created_at=datetime(2026, 10, 1, tzinfo=UTC))
    await world.sie_import()
    result = await world.run(trigger="initial", signer=PRESENT)
    assert matches(result, ok=True, from_date="2026-09-24", history_window="extended")
    assert matches(world.reads[0], fromDate="2026-09-24", options={"rawInsertOnly": True, "skipAutoCategorization": True})
    assert matches(world.persist_result.last[1]["initialSync"], requestedFrom="2026-09-24", returnedMin="2026-10-05", lookbackDays=18)
    # Viewers get raw inserts: no synced event and no sweep for them.
    assert world.bus.events == []
    assert world.sweeps == []

  async def test_leaves_a_first_import_owed_when_the_service_read_stopped_before_the_bank_ran_out_of_pages(self, world: World) -> None:
    # PH 195: the rows that came are stored, and the next sync asks again.
    await world.connection(**FIRST_IMPORT)
    world.default = read(truncated=True)
    assert matches(await world.run(trigger="initial"), ok=True)
    assert matches(world.persist_result.last[1], connectionId=world.id, initialSync=None)

  async def test_treats_an_unanswered_sie_overlap_check_as_an_overlap(self, world: World) -> None:
    await world.connection(**FIRST_IMPORT)
    await world.session.execute(text("ALTER TABLE sie_imports RENAME TO sie_imports_gone"))
    world.default = read(world.stored, imported=12)
    assert matches(await world.run(**CRON), ok=True)
    assert world.reads[0]["options"] == {"skipAutoCategorization": True}
    assert len(world.sweeps) == 1
    [(message, meta)] = world.log.calls["error"]
    assert message == "SIE overlap check failed: treating the window as covered by an import"
    assert matches(meta, connectionId=world.id, code="42P01")

  async def test_links_a_first_import_over_sie_imported_books_to_the_existing_verifikat(self, world: World) -> None:
    # crm#1282
    await world.connection(**FIRST_IMPORT)
    await world.sie_import()
    world.default = read(world.stored, imported=327, returnedMinBookingDate="2024-09-23")
    assert matches(await world.run(**CRON), ok=True)
    [sweep] = world.sweeps
    assert matches(sweep, company_id=str(world.company), user_id=str(world.user), connection_id=world.id, ledger_accounts=["1930"], returned_min="2024-09-23")

  async def test_does_not_sweep_when_no_completed_sie_import_covers_the_window(self, world: World) -> None:
    await world.connection(**FIRST_IMPORT)
    await world.run(**CRON)
    assert world.sweeps == []

  async def test_a_first_import_the_cron_retries_after_the_extended_window_closed_asks_for_the_ordinary_window_and_says_so(self, world: World) -> None:
    bank = Connect(88, 60)
    await world.connection(**FIRST_IMPORT, created_at=NOW - 3 * HOUR)
    result = await world.run(**CRON, connect=bank)
    assert matches(result, ok=True, from_date="2026-07-16", to_date="2026-10-12", history_window="ordinary")
    assert world.reads[0]["fromDate"] == "2026-07-16"
    assert matches(world.persist_result.last[1]["initialSync"], requestedFrom="2026-07-16", lookbackDays=88)
    assert bank.asked == [(str(world.company), "SWEDSESS")]

    # Inside the window the extended range stands for the person present only. Three days off the bank's listed edge (760): a
    # dateFrom exactly on it is refused by some banks.
    await world.connection(**FIRST_IMPORT, created_at=NOW - 20 * MINUTE)
    result = await world.run(trigger="initial", signer=PRESENT, connect=bank)
    assert matches(result, ok=True, from_date="2024-09-15", history_window="extended")

  async def test_a_first_import_nobody_is_present_for_asks_for_the_ordinary_window_even_while_the_extended_one_is_open(self, world: World) -> None:
    # Swedbank, 2026-10-26: refused with "Mandatory header is missing: PSU-User-Agent".
    for who, from_date, window in (
      (CRON, "2026-07-16", "ordinary"),
      # An agent's sync carries no IP address: nobody is at the bank either.
      ({"trigger": "agent"}, "2026-07-16", "ordinary"),
      ({"trigger": "manual", "signer": PRESENT}, "2024-09-15", "extended"),
    ):
      await world.connection(**FIRST_IMPORT, created_at=NOW - 15 * MINUTE)
      assert matches(await world.run(**who, connect=Connect(88, 60)), ok=True, from_date=from_date, history_window=window)
      assert world.reads[-1]["fromDate"] == from_date

  @pytest.mark.parametrize(
    ("period", "imported", "from_date"),
    [
      ("2026-01-01", None, "2026-01-01"),
      # A migration through 2026-09-14: the start is inside the ordinary window, which still comes whole.
      ("2025-01-01", "2026-09-14", "2026-07-16"),
      # Onboarding, no fiscal period yet: the whole extended range.
      (None, None, "2024-09-15"),
    ],
  )
  async def test_starts_a_first_import_at_the_books_start_never_short_of_the_ordinary_window_and_unchanged_without_a_fiscal_period(
    self, period: str | None, imported: str | None, from_date: str, world: World
  ) -> None:
    # crm#1647
    await world.connection(**FIRST_IMPORT)
    if period:
      await world.books(period, imported)
    assert matches(await world.run(trigger="initial", signer=PRESENT), ok=True, from_date=from_date, history_window="extended")
    assert world.reads[0]["fromDate"] == from_date
    assert world.persist_result.last[1]["initialSync"]["requestedFrom"] == from_date

  async def test_clamps_the_incremental_window_to_the_banks_transaction_history_max_days(self, world: World) -> None:
    await world.connection(last_synced_at=NOW - 400 * DAY)
    result = await world.run(**CRON, connect=Connect(30, 60))
    assert matches(result, ok=True, from_date="2026-09-12", to_date="2026-10-12")
    assert "history_window" not in result
    assert world.reads[0]["fromDate"] == "2026-09-12"

  async def test_answers_the_cooldown_after_a_recent_sync_or_a_held_lease_and_a_lost_claim(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.connection(last_synced_at=NOW - MINUTE)
    assert matches(await world.run(), ok=False, code="BANK_SYNC_COOLDOWN", retry_after_seconds=14 * 60)
    await world.connection(sync_lease_until=NOW + 5 * MINUTE)
    assert matches(await world.run(), ok=False, code="BANK_SYNC_COOLDOWN", retry_after_seconds=300)
    await world.connection()
    monkeypatch.setattr(bank_feed_lease, "claim_bank_feed_lease", AsyncSpy(False))
    assert matches(await world.run(), ok=False, code="BANK_SYNC_COOLDOWN")
    assert world.reads == []

  async def test_reads_a_long_lease_as_a_spent_budget_and_does_not_call_the_bank(self, world: World) -> None:
    await world.connection(sync_lease_until=NOW + 6 * HOUR)
    assert matches(await world.run(), ok=False, code="BANK_RATE_LIMITED", retry_after_seconds=6 * 3600)
    assert world.reads == []

  async def test_lets_a_person_at_the_screen_read_through_a_hold_puts_it_back_when_that_read_fails_and_keeps_an_agent_away(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    person: dict[str, Any] = {"trigger": "manual", "signer": PRESENT}
    held_until = NOW + 10 * HOUR
    await world.connection(sync_lease_until=held_until)
    assert matches(await world.run(**person), ok=True)
    assert await world.lease() == NOW + SYNC_COOLDOWN_MS

    world.answers = [ProviderUnavailableError("timeout", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502)]
    await world.connection(sync_lease_until=held_until)
    assert matches(await world.run(**person), ok=False, code="BANK_SYNC_FAILED")
    assert await world.lease() == held_until

    # No person present (an agent, the cron): the hold stands.
    world.reads.clear()
    assert matches(await world.run(trigger="agent"), ok=False, code="BANK_RATE_LIMITED")
    # A concurrent claim or a newer hold changed the lease: the take-over loses, nothing is read.
    monkeypatch.setattr(bank_feed_lease, "take_over_bank_feed_hold", AsyncSpy(False))
    assert matches(await world.run(**person), ok=False, code="BANK_SYNC_COOLDOWN")
    assert world.reads == []

  async def test_skips_the_membership_check_for_the_cron_and_refuses_a_stranger_otherwise(self, world: World) -> None:
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": world.company})
    owner = await insert_user(world.session)
    await world.connection(user_id=owner)
    assert matches(await world.run(**CRON), ok=True)
    # Unattended, but never anonymous: the PSU-ID the consent was created with (by connection), else the owner's number on
    # file.
    assert matches(world.party.last[1], userId=str(owner), connectionId=world.id, signer=UNATTENDED)
    await world.connection()
    assert await world.run() == {"ok": False, "code": "NOT_FOUND", "connection_id": world.id}

  async def test_checks_the_cron_deadline_before_each_account_the_unread_one_leaves_the_connection_due_the_rows_read_are_announced(
    self, world: World, clock: dict[str, float]
  ) -> None:
    # One account read can wait 120 s at Connect; the budget used to be checked only before a connection.
    deadline = soon()
    await world.connection(accounts_data=[{"uid": "A", **SEK_1930}, {"uid": "B", **SEK_1930}])
    world.answers = [past_deadline(clock, deadline, read(world.stored))]
    assert matches(await world.run(**CRON, deadlineMs=deadline), ok=False, code="BANK_SYNC_COOLDOWN", connection_id=world.id, deadline_reached=True)
    assert world.uids() == ["A"]
    # Not stamped as synced, and not a failure on the row.
    assert world.persist_result.calls == []
    assert world.persist_failure.calls == []
    # The rows of the account that was read are announced now: the next read finds them as duplicates.
    assert world.announced() == [world.stored]

  async def test_gives_its_claim_back_when_the_deadline_stops_it_so_a_persons_synka_nu_is_not_answered_with_a_cooldown(self, world: World) -> None:
    assert (await world.run(**CRON, deadlineMs=time.time() * 1000 - 1))["deadline_reached"] is True
    assert await world.lease() == NOW

  async def test_reads_nothing_when_the_deadline_has_passed_before_the_first_account_and_a_sync_without_one_is_never_stopped(self, world: World) -> None:
    assert matches(await world.run(**CRON, deadlineMs=time.time() * 1000 - 1), ok=False, deadline_reached=True)
    assert world.reads == []
    assert world.persist_result.calls == []
    assert matches(await world.run(**CRON), ok=True)

  async def test_announces_the_rows_the_failing_account_itself_stored(self, world: World) -> None:
    # Both raises came after ingest had stored rows, and their ids were lost: the next read found them as duplicates.
    a1, b1, b2 = await world.tx(3)
    for failure in (RuntimeError("Bank transaction persistence failed: duplicate key"), ConsentOverError("over")):

      def failing(input_: dict[str, Any], failure: Exception = failure) -> dict[str, Any]:
        input_["onStored"]([b1, b2])
        raise failure

      world.bus.events.clear()
      world.answers = [read([a1]), failing]
      await world.connection(accounts_data=[{"uid": "A", **SEK_1930}, {"uid": "B", **SEK_1930}])
      assert (await world.run(**CRON))["ok"] is False
      [announced] = world.announced()
      assert sorted(announced) == sorted([a1, b1, b2])

  async def test_announces_what_an_earlier_account_stored_when_a_later_one_fails_on_an_ordinary_sync_too(self, world: World) -> None:
    await world.connection(accounts_data=[{"uid": "A", **SEK_1930}, {"uid": "B", **SEK_1930}])
    world.answers = [read(world.stored), ProviderUnavailableError("timeout", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502)]
    assert (await world.run(**CRON))["ok"] is False
    assert len(world.announced()) == 1

  async def test_an_unattended_read_sends_the_psu_id_the_consent_was_created_with_and_no_ip_address_or_user_agent(self, world: World) -> None:
    kept = {**PARTY, "personalNumber": "198001019879"}
    world.party.answer = {"ok": True, "source": "signatory_link", "party": kept}
    assert matches(await world.run(**CRON), ok=True)
    assert matches(world.party.last[1], connectionId=world.id, signer=UNATTENDED)
    assert world.reads[0]["party"] == kept


@pytest.mark.asyncio
class TestAFirstImportOverSeveralAccounts:
  IBANS = {"A": "SE4550000000058398257466", "B": "SE3550000000054910000003"}

  async def first_import(self, world: World, own: dict[str, str] | None = None, taken_over: str | None = None) -> None:
    """The connection, made three hours ago with accounts A and B; `own`: each account's newest stored day; `taken_over`: the
    newest day of the rows stored before the connection was made."""
    await world.connection(
      **FIRST_IMPORT, created_at=NOW - 3 * HOUR, accounts_data=[{"uid": uid, "iban": iban, **SEK_1930} for uid, iban in self.IBANS.items()]
    )
    for uid, day in (own or {}).items():
      await world.tx(
        bank_connection_id=UUID(world.id),
        tx_date=date.fromisoformat(day),
        external_id=f"eb_{self.IBANS[uid]}_{day}_{uuid4().int % 10**9}_0",
        created_at=datetime.fromtimestamp((NOW - HOUR) / 1000, UTC),
      )
    if taken_over:
      await world.tx(bank_connection_id=UUID(world.id), tx_date=date.fromisoformat(taken_over), created_at=datetime(2026, 10, 2, tzinfo=UTC))

  async def test_cut_after_one_account_by_the_deadline_the_next_attempt_still_asks_the_other_for_its_whole_history(
    self, world: World, clock: dict[str, float]
  ) -> None:
    # The window used to start at the connection's newest row, so B was asked for one week and the import was then marked done:
    # B's history was short for good.
    deadline = soon()
    await self.first_import(world)
    world.answers = [past_deadline(clock, deadline, read(world.stored))]
    assert (await world.run(**CRON, deadlineMs=deadline))["deadline_reached"] is True
    assert world.uids() == ["A"]
    assert world.persist_result.calls == []

    # The next attempt: A has stored rows through today, B none.
    clock.clear()
    world.reads.clear()
    world.default = read()
    await self.first_import(world, {"A": "2026-10-12"})
    result = await world.run(**CRON)
    # A overlaps its own rows by a week; B gets the whole ordinary window.
    assert (world.from_of("A"), world.from_of("B")) == ("2026-10-05", "2026-07-16")
    assert matches(result, ok=True, from_date="2026-07-16")
    assert matches(world.persist_result.last[1]["initialSync"], requestedFrom="2026-07-16", lookbackDays=88)

  async def test_a_failure_on_the_second_account_leaves_its_history_whole_too_and_the_rows_the_first_stored_are_announced(self, world: World) -> None:
    await self.first_import(world)
    world.answers = [read(world.stored[:1]), ProviderUnavailableError("timeout", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502)]
    assert matches(await world.run(**CRON), ok=False, code="BANK_SYNC_FAILED")
    # Before, A's rows stayed unannounced: matching and the forecast never saw them.
    assert world.announced() == [world.stored[:1]]

    world.reads.clear()
    world.default = read()
    await self.first_import(world, {"A": "2026-10-12"})
    await world.run(**CRON)
    assert (world.from_of("A"), world.from_of("B")) == ("2026-10-05", "2026-07-16")

  async def test_reads_the_accounts_that_have_stored_nothing_first_so_a_retry_spends_no_accounts_reads_twice_before_the_rest(
    self, world: World, clock: dict[str, float]
  ) -> None:
    deadline = soon()
    await self.first_import(world, {"A": "2026-10-12"})
    world.answers = [past_deadline(clock, deadline, read(world.stored[:1]))]
    assert (await world.run(**CRON, deadlineMs=deadline))["deadline_reached"] is True
    assert world.uids() == ["B"]

    # Without the deadline both are read, B first.
    clock.clear()
    world.reads.clear()
    world.default = read()
    await world.run(**CRON)
    assert world.uids() == ["B", "A"]

  async def test_overlaps_the_history_the_connection_took_over_by_a_week_for_an_account_with_no_rows_of_its_own(self, world: World) -> None:
    # A switch from Enable Banking: the old connection's rows were moved over, stored before this connection was made.
    await self.first_import(world, taken_over="2026-10-01")
    world.default = read()
    assert matches(await world.run(**CRON), ok=True, from_date="2026-09-24")
    assert [r["fromDate"] for r in world.reads] == ["2026-09-24", "2026-09-24"]


@pytest.mark.asyncio
class TestAFailedRead:
  async def test_flips_the_row_to_expired_when_the_consent_is_over(self, world: World) -> None:
    world.answers = [ConsentOverError("over", status=410)]
    assert matches(await world.run(), ok=False, code="BANK_SESSION_EXPIRED", status="expired")
    assert matches(world.persist_failure.last[1], status="expired", message=CONSENT_EXPIRED_MESSAGE)
    assert matches(world.failure_event(), provider="open_payments", errorClass="session_expired", status="expired", httpStatus=410)

  @pytest.mark.parametrize(
    ("provider_code", "message"),
    [
      # crm#1355: the bank refused every unattended read and the row sat in 'error' while the cron asked again every six hours.
      (
        "PSU_CREDENTIALS_INVALID",
        "Det valda avtalet överensstämmer inte med företagets organisationsnummer. Kontrollera uppgifterna."
        + " Förnya kopplingen med BankID för att fortsätta synka.",
      ),
      # A read refused as AUTHENTICATION_FAILED never passed again without a renewal in production.
      ("AUTHENTICATION_FAILED", READ_AUTHENTICATION_REFUSED_MESSAGE),
    ],
  )
  async def test_flips_the_row_to_expired_with_the_codes_own_sentence_when_the_bank_refuses_for_good_and_stops_asking(
    self, provider_code: str, message: str, world: World
  ) -> None:
    await world.connection(status="error")
    world.answers = [BankFeedRefusedError("refused", code="CONNECTOR_AIS_REFUSED", status=422, provider_code=provider_code)]
    assert matches(await world.run(**CRON), ok=False, code="BANK_SESSION_EXPIRED", status="expired")
    assert consent_refused_message(provider_code) == message
    assert "Försök igen" not in READ_AUTHENTICATION_REFUSED_MESSAGE
    assert matches(world.persist_failure.last[1], status="expired", message=message)
    # Only the ordinary claim: no hold for another try.
    assert await world.lease() == NOW + SYNC_COOLDOWN_MS
    assert matches(world.failure_event(), errorClass="consent_refused", status="expired", ebCode=provider_code)
    assert world.log.calls["error"] == []

  async def test_treats_a_lower_case_permanent_code_the_same_and_leaves_a_refusal_without_one_in_error_for_the_next_run(self, world: World) -> None:
    world.answers = [BankFeedRefusedError("refused", code="CONNECTOR_AIS_REFUSED", status=422, provider_code="psu_rights_missing")]
    assert matches(await world.run(), ok=False, code="BANK_SESSION_EXPIRED", status="expired")
    assert matches(world.persist_failure.last[1], status="expired", message=consent_refused_message("PSU_RIGHTS_MISSING"))

    await world.connection()
    world.answers = [BankFeedRefusedError("refused", code="CONNECTOR_AIS_REFUSED", status=422, provider_code="FORMAT_ERROR")]
    assert matches(await world.run(**CRON), ok=False, code="BANK_SYNC_FAILED", status="error")
    assert matches(world.persist_failure.last[1], status="error", message=SYNC_FAILED_MESSAGE)
    assert await world.lease() == NOW + 6 * HOUR

  async def test_holds_the_lease_for_the_retry_after_on_a_spent_budget_else_half_a_day_and_leaves_the_row_alone(self, world: World) -> None:
    world.answers = [RateLimitedError("budget", retry_after_seconds=7200)]
    assert matches(await world.run(), ok=False, code="BANK_RATE_LIMITED", status="active", retry_after_seconds=7200)
    assert await world.lease() == NOW + 7200_000
    assert world.persist_failure.calls == []

    await world.connection()
    world.answers = [RateLimitedError("budget")]
    assert (await world.run())["retry_after_seconds"] == RATE_LIMIT_COOLDOWN_MS / 1000

  async def test_holds_the_lease_for_the_banks_short_throttle_only_never_the_budget_hold_and_leaves_the_row_alone(self, world: World) -> None:
    world.answers = [BankThrottledError("busy", retry_after_seconds=45)]
    result = await world.run()
    assert matches(result, ok=False, code="BANK_THROTTLED", status="active", retry_after_seconds=60, next_allowed_at=iso_ms(NOW + MINUTE))
    # The ordinary claim outlasts it: a hold only ever extends.
    assert await world.lease() == NOW + SYNC_COOLDOWN_MS
    assert world.persist_failure.calls == []
    assert matches(world.failure_event(), errorClass="throttled", cooldownSeconds=60)

    # A longer Retry-After is honoured up to an ordinary claim: the hold still reads as a cooldown, not a spent budget.
    await world.connection()
    world.answers = [BankThrottledError("busy", retry_after_seconds=3600)]
    assert matches(await world.run(), code="BANK_THROTTLED", retry_after_seconds=SYNC_COOLDOWN_MS / 1000)
    assert rate_limit_hold_until({"sync_lease_until": iso_ms(NOW + SYNC_COOLDOWN_MS)}, NOW) is None

  async def test_leaves_the_row_untouched_when_the_provider_is_unavailable_and_parks_an_unknown_failure_in_error(self, world: World) -> None:
    world.answers = [ProviderUnavailableError("down", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502)]
    assert matches(await world.run(), ok=False, code="BANK_SYNC_FAILED", status="active")
    assert world.persist_failure.calls == []

    await world.connection()
    world.answers = [RuntimeError("boom")]
    assert matches(await world.run(), ok=False, code="BANK_SYNC_FAILED", status="error")
    assert matches(world.persist_failure.last[1], status="error", message=SYNC_FAILED_MESSAGE)
    # Our own code and status only: never a provider body.
    assert matches(world.failure_event(), errorClass="unknown", diagnostic="Error")

  async def test_holds_a_failed_unattended_read_for_six_hours_and_never_holds_a_persons_synka_nu(self, world: World) -> None:
    timeout = ProviderUnavailableError("timeout", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502)
    for who, error, until in (
      (CRON, timeout, NOW + 6 * HOUR),
      (CRON, RuntimeError("refused"), NOW + 6 * HOUR),
      ({"trigger": "manual"}, timeout, NOW + SYNC_COOLDOWN_MS),
    ):
      await world.connection()
      world.answers = [error]
      assert matches(await world.run(**who), ok=False, code="BANK_SYNC_FAILED")
      assert await world.lease() == until

  async def test_stores_the_picker_advice_on_an_unresolved_route_and_reports_an_obsolete_result_as_a_failure(self, world: World) -> None:
    route = world.route.answer
    world.route.answer = CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "PT409")
    assert matches(await world.run(), ok=False, code="BANK_SYNC_FAILED")
    assert world.persist_route.last[1] == {"companyId": str(world.company), "connectionId": world.id}

    await world.connection()
    world.route.answer = route
    world.persist_result.answer = BankSyncResultObsoleteError("session_changed")
    assert matches(await world.run(), ok=False, code="BANK_SYNC_FAILED")
    assert world.persist_failure.calls == []


@pytest.mark.asyncio
class TestADatabaseErrorDuringARead:
  """Fortknox only: in the TS each statement stands alone, here a failed one takes the sync's transaction with it."""

  @pytest_asyncio.fixture(autouse=True)
  async def two_accounts(self, world: World) -> AsyncIterator[None]:
    # The run's own session, on the test's connection: a commit releases a savepoint and a rollback goes back to the last one,
    # as in production; the session fixture's rollback would take the whole test.
    sessions = async_sessionmaker(bind=world.session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    world.monkeypatch.setattr(bank_sync_failure, "persist_bank_sync_failure", world.real_persist_failure)
    async with sessions() as world.session:
      await world.connection(accounts_data=[{"uid": "A", **SEK_1930}, {"uid": "B", **SEK_1930}])
      await world.session.commit()
      yield

  async def _parked(self, world: World, lease: float) -> None:
    row = (await world.session.execute(text("SELECT status, error_message FROM bank_connections WHERE id = :id"), {"id": world.id})).one()
    assert tuple(row) == ("error", SYNC_FAILED_MESSAGE)
    assert await world.lease() == lease
    assert matches(world.failure_event(), errorClass="unknown", status="error")

  async def _rows(self, world: World, ids: list[str]) -> set[str]:
    rows = await world.session.execute(text("SELECT id FROM transactions WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
    return {str(i) for i in rows.scalars()}

  def _account_that_stores_then_fails(self, world: World, stored: list[str], *, savepoint: bool) -> Callable[[dict[str, Any]], Any]:
    async def failing(input_: dict[str, Any]) -> None:
      stored.extend(await world.tx())
      input_["onStored"](list(stored))
      if savepoint:
        async with world.session.begin_nested():
          await world.session.execute(text("SELECT 1/0"))
      await world.session.execute(text("SELECT 1/0"))

    return failing

  def _account_that_stores(self, world: World, stored: list[str]) -> Callable[[dict[str, Any]], Any]:
    async def storing(_input: dict[str, Any]) -> dict[str, Any]:
      stored.extend(await world.tx())
      return read(list(stored))

    return storing

  async def test_a_statement_that_aborts_the_transaction_still_parks_holds_and_announces_the_earlier_account(self, world: World) -> None:
    first: list[str] = []
    second: list[str] = []
    world.answers = [self._account_that_stores(world, first), self._account_that_stores_then_fails(world, second, savepoint=False)]
    assert matches(await world.run(**CRON), ok=False, code="BANK_SYNC_FAILED", status="error")
    await self._parked(world, NOW + 6 * HOUR)
    # The failing account's own row went with the transaction, so it is not announced either.
    assert await self._rows(world, [*first, *second]) == set(first)
    assert world.announced() == [first]

  async def test_a_failure_inside_a_savepoint_keeps_and_announces_the_failing_accounts_rows_too(self, world: World) -> None:
    first: list[str] = []
    second: list[str] = []
    world.answers = [self._account_that_stores(world, first), self._account_that_stores_then_fails(world, second, savepoint=True)]
    assert matches(await world.run(**CRON), ok=False, code="BANK_SYNC_FAILED", status="error")
    await self._parked(world, NOW + 6 * HOUR)
    assert await self._rows(world, [*first, *second]) == {*first, *second}
    assert [sorted(ids) for ids in world.announced()] == [sorted([*first, *second])]

  async def test_a_database_error_in_the_route_read_parks_the_row_without_losing_the_transaction(self, world: World) -> None:
    async def failing_route(session: AsyncSession, *_args: Any) -> None:
      await session.execute(text("SELECT 1/0"))

    recover_transaction = bank_sync_failure.recover_transaction
    lost: list[bool] = []

    async def recover(session: AsyncSession) -> bool:
      lost.append(await recover_transaction(session))
      return lost[-1]

    world.monkeypatch.setattr(bank_sync_failure, "recover_transaction", recover)
    world.monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route", failing_route)
    assert matches(await world.run(**CRON), ok=False, code="BANK_SYNC_FAILED", status="error")
    assert lost == [False]
    await self._parked(world, NOW + 6 * HOUR)

  async def test_a_hold_a_person_took_over_is_put_back_after_an_aborted_transaction(self, world: World) -> None:
    held = NOW + 5 * HOUR
    await world.connection(sync_lease_until=held)
    await world.session.commit()
    world.answers = [self._account_that_stores_then_fails(world, [], savepoint=False)]
    assert matches(await world.run(trigger="manual", signer=PRESENT), ok=False, code="BANK_SYNC_FAILED", status="error")
    await self._parked(world, held)
