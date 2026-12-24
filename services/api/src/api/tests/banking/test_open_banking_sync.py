"""Port of src/app/api/extensions/enable-banking/sync/cron/__tests__/route.test.ts (37): the hourly bank sync, now the
`open_banking.sync` actor (run_bank_sync).

As in the TS, syncAccountTransactions and getCompanyIdsWithCapability are replaced and everything else runs: the
plan, the sync lease, the persist RPCs, the failure classification. The TS's in-memory bank_connections are rows
(companies inserted with triggers off), its fake timers an injected clock and a short report deadline. Every company
group gets the test's one session, so one lock serializes the run's database steps. It is let go while the fake bank
call waits, outside the savepoint sync_all_accounts would hold, so that function is replaced by its plain loop.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
import pytest_asyncio
from api.cash_accounts.manage import CashAccountRpcError
from api.common.abort import abort_error
from api.common.cron_context import CronContext
from api.companies import capabilities
from api.events.bus import event_bus
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import api_client, jobs, run_connection_sync
from api.settings import settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions.bank_sync import BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EPOCH = "1970-01-01T00:00:00.000Z"
HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS


def uid(name: str) -> str:
  """A uuid that sorts like the TS's string id (the plan orders equal sync times by id): the name's bytes, padded."""
  raw = name.encode().hex()
  if len(raw) > 32:
    return str(uuid5(NAMESPACE_URL, f"fortknox-test/{name}"))
  return str(UUID(raw.ljust(32, "0")))


def company_id(index: int) -> str:
  return f"11111111-1111-4111-8111-{index:012d}"


def iso(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


def hours_ago(hours: float) -> str:
  return iso(now_ms() - hours * HOUR_MS)


class Logger:
  def __init__(self) -> None:
    self.lines: list[tuple[str, str]] = []

  def bind(self, **_: Any) -> "Logger":
    return self

  def _log(self, level: str) -> Callable[..., None]:
    return lambda message, *a, **k: self.lines.append((level, message))

  def __getattr__(self, level: str) -> Callable[..., None]:
    return self._log(level)

  def errors(self) -> list[str]:
    return [m for level, m in self.lines if level == "error"]


class Harness:
  def __init__(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.monkeypatch = monkeypatch
    self.user = str(user.id)
    self.names: dict[str, str] = {}
    self.sync_calls: list[list[Any]] = []
    self.sync_impl: Callable[..., Any] = self._ok
    self.entitled: Callable[[list[str]], Any] = lambda ids: set(ids)
    self.capability_hook: Callable[[], Any] | None = None
    self.clock: float | None = None
    self.log = Logger()
    self.companies: set[str] = set()
    self.db_lock = asyncio.Lock()

    async def sync_account_transactions(*args: Any) -> Any:
      self.sync_calls.append([self.names.get(str(args[3]), args[3]), *args[4:]])
      return await self.sync_impl(*args)

    async def entitled(_s: Any, ids: list[str], key: str) -> set[str]:
      assert key == "bank_sync"
      if self.capability_hook:
        await self.capability_hook()
      return set(self.entitled(ids))

    async def notify(*_: Any) -> None:
      return None

    async def sync_all_accounts(*args: Any) -> list[Any]:
      session_, company, user_id, connection_id, accounts, *rest = args
      self.db_lock.release()
      try:
        return [await sync_account_transactions(session_, company, user_id, connection_id, account, *rest) for account in accounts]
      finally:
        await self.db_lock.acquire()

    monkeypatch.setattr(run_connection_sync, "sync_all_accounts", sync_all_accounts)
    monkeypatch.setattr(capabilities, "get_company_ids_with_capability", entitled)
    monkeypatch.setattr(jobs, "send_consent_expiry_notification", notify)
    fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)

  async def _ok(self, *_: Any) -> Any:
    return {"imported": 0, "duplicates": 0, "errors": 0}

  def now(self) -> float:
    return self.clock if self.clock is not None else now_ms()

  async def ensure_companies(self, ids: list[str]) -> None:
    fresh = [i for i in dict.fromkeys(ids) if i not in self.companies]
    if not fresh:
      return
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.session.execute(
      text("INSERT INTO companies (id, name, entity_type, created_by) SELECT i, 'Bolag', 'aktiebolag', CAST(:u AS uuid) FROM unnest(CAST(:ids AS uuid[])) i"),
      {"ids": fresh, "u": self.user},
    )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    self.companies.update(fresh)

  async def add(self, rows: list[dict[str, Any]]) -> None:
    full = [connection(**r) for r in rows]
    await self.ensure_companies([r["company_id"] for r in full])
    for r in full:
      self.names[uid(r["id"])] = r["id"]
    payload = [{**r, "id": uid(r["id"]), "user_id": self.user} for r in full]
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.session.execute(
      text("""INSERT INTO bank_connections (id, company_id, user_id, bank_name, session_id, status, consent_expires, accounts_data,
                initial_sync_completed_at, initial_sync_requested_from, last_synced_at, sync_lease_until, error_message)
              SELECT (r->>'id')::uuid, (r->>'company_id')::uuid, (r->>'user_id')::uuid, r->>'bank_name', r->>'session_id', r->>'status',
                     (r->>'consent_expires')::timestamptz, r->'accounts_data', (r->>'initial_sync_completed_at')::timestamptz,
                     (r->>'initial_sync_requested_from')::date,
                     (r->>'last_synced_at')::timestamptz, (r->>'sync_lease_until')::timestamptz, r->>'error_message'
                FROM jsonb_array_elements(CAST(:rows AS jsonb)) r"""),
      {"rows": json.dumps(payload)},
    )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def row(self, name: str) -> dict[str, Any]:
    found = (
      (
        await self.session.execute(
          text("SELECT status, error_message, last_synced_at, sync_lease_until, session_id FROM bank_connections WHERE id = :id"), {"id": uid(name)}
        )
      )
      .mappings()
      .one()
    )
    return dict(found)

  async def run(self, **config: Any) -> dict[str, Any]:
    @asynccontextmanager
    async def opener() -> AsyncIterator[AsyncSession]:
      yield self.session

    cfg = jobs.BankSyncRunConfig(now_ms=self.now, **config)
    return await jobs.run_bank_sync(opener, CronContext(request_id="cron_test", log=self.log), config=cfg, db_lock=self.db_lock)  # type: ignore[arg-type]

  async def announced(self, body: Callable[[], Any]) -> list[Any]:
    """The transaction.synced payloads `body` announces, handlers not run."""
    seen: list[Any] = []

    async def emit(evt: Any, **_: Any) -> None:
      if evt.type == "transaction.synced":
        seen.append(evt.payload)

    self.monkeypatch.setattr(event_bus, "emit", emit)
    await body()
    return seen

  async def store(self, name: str, company: str) -> str:
    """A transaction row a sync stored."""
    tx_id = uid(name)
    await self.ensure_companies([company])
    async with replica(self.session):
      await insert_transaction(self.session, UUID(company), UUID(self.user), id=tx_id)
    return tx_id

  def synced(self) -> list[str]:
    return [c[0] for c in self.sync_calls]


def connection(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "conn-1",
    "company_id": "company-1",
    "bank_name": "TestBank",
    "session_id": "sess-1",
    "status": "active",
    "consent_expires": "2099-01-01T00:00:00Z",
    "accounts_data": [{"uid": "acc-1", "currency": "SEK", "enabled": True}],
    "initial_sync_completed_at": "2026-01-01T00:00:00Z",
    "last_synced_at": None,
    "sync_lease_until": EPOCH,
    "error_message": None,
    **{k: (uid(v) if k == "company_id" and not str(v).startswith("11111111") and not str(v).startswith("00000000") else v) for k, v in overrides.items()},
  } | ({"company_id": uid("company-1")} if "company_id" not in overrides else {})


def fleet(count: int, **overrides: Any) -> list[dict[str, Any]]:
  return [{"id": f"conn-{i:04d}", "company_id": company_id(i), **overrides} for i in range(count)]


@pytest_asyncio.fixture
async def h(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Harness:
  return Harness(session, user, monkeypatch)


class ManualSyncs:
  """A sync fake whose calls the test resolves by hand."""

  def __init__(self, h: Harness) -> None:
    self.started: list[str] = []
    self.events: dict[str, asyncio.Event] = {}

    async def impl(*args: Any) -> Any:
      name = h.names[str(args[3])]
      self.started.append(name)
      event = self.events.setdefault(name, asyncio.Event())
      await event.wait()
      return {"imported": 0, "duplicates": 0, "errors": 0}

    h.sync_impl = impl

  def finish(self, name: str) -> None:
    self.events.setdefault(name, asyncio.Event()).set()

  def finish_all(self) -> None:
    for name in list(self.started):
      self.finish(name)


async def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
  async with asyncio.timeout(timeout):
    while not predicate():
      await asyncio.sleep(0.005)


class TestWhichConnectionsARunTakes:
  async def test_skips_a_connection_synced_within_the_day_and_takes_an_overdue_one(self, h: Harness) -> None:
    await h.add(
      [
        {"id": "fresh", "company_id": company_id(1), "last_synced_at": hours_ago(2)},
        {"id": "overdue", "company_id": company_id(2), "last_synced_at": hours_ago(30)},
      ]
    )
    body = await h.run()
    assert h.synced() == ["overdue"]
    assert {k: body[k] for k in ("eligible", "fresh", "due", "completed")} == {"eligible": 2, "fresh": 1, "due": 1, "completed": 1}
    assert body["oldestOverdueHours"] == 7

  async def test_selects_an_entitled_connection_after_fifty_ineligible_queue_rows(self, h: Harness) -> None:
    await h.add(
      [
        *({"id": f"free-{i}", "company_id": f"00000000-0000-4000-8000-{i:012d}"} for i in range(50)),
        {"id": "paid-connection", "company_id": "11111111-1111-4111-8111-111111111111"},
      ]
    )
    h.entitled = lambda ids: {"11111111-1111-4111-8111-111111111111"}
    body = await h.run()
    assert h.synced() == ["paid-connection"]
    assert {k: body[k] for k in ("processed", "notEntitled", "eligible")} == {"processed": 1, "notEntitled": 50, "eligible": 1}

  async def test_works_through_more_than_one_batch_of_due_connections_over_successive_runs(self, h: Harness) -> None:
    await h.add(fleet(650))
    first = await h.run()
    assert {k: first[k] for k in ("due", "selected", "completed", "deferredByBatchLimit")} == {
      "due": 650,
      "selected": 300,
      "completed": 300,
      "deferredByBatchLimit": 350,
    }
    second = await h.run()
    assert {k: second[k] for k in ("due", "selected", "deferredByBatchLimit")} == {"due": 350, "selected": 300, "deferredByBatchLimit": 50}
    third = await h.run()
    assert {k: third[k] for k in ("due", "selected", "deferredByBatchLimit")} == {"due": 50, "selected": 50, "deferredByBatchLimit": 0}
    fourth = await h.run()
    assert {k: fourth[k] for k in ("due", "fresh", "processed")} == {"due": 0, "fresh": 650, "processed": 0}
    # Every connection exactly once: a finished sync is fresh for the next run.
    assert len(h.synced()) == 650
    assert len(set(h.synced())) == 650

  async def test_leaves_a_connection_with_every_account_deselected_out_of_the_work_list(self, h: Harness) -> None:
    await h.add([{"accounts_data": [{"uid": "acc-1", "currency": "SEK", "enabled": False}]}])
    body = await h.run()
    assert h.synced() == []
    assert (body["noAccounts"], body["due"]) == (1, 0)

  async def test_never_fetches_a_mirror_card_account_even_one_an_old_row_still_has_switched_on(self, h: Harness) -> None:
    def accounts(main_on: bool, card: str) -> list[dict[str, Any]]:
      return [
        {"uid": "main", "currency": "SEK", "enabled": main_on, "iban": "SE1"},
        {"uid": "card", "currency": "SEK", "enabled": True, "name": card},
      ]

    await h.add(
      [
        {"id": "conn-svea", "accounts_data": accounts(True, "SVEA_MQ_Debit_B2B")},
        # Only the card left on: nothing to fetch, so not a due connection.
        {"id": "conn-card-only", "company_id": company_id(2), "accounts_data": accounts(False, "BOKIO_Debit_Business")},
      ]
    )
    body = await h.run()
    [(name, account, *_)] = h.sync_calls
    assert (name, account["uid"]) == ("conn-svea", "main")
    assert body["noAccounts"] == 1

  async def test_leaves_the_rows_of_another_aggregator_alone(self, h: Harness) -> None:
    await h.add([{"id": "op-active", "company_id": company_id(1)}, {"id": "op-pending", "company_id": company_id(2), "status": "pending"}])
    async with replica(h.session):
      await h.session.execute(
        text("""UPDATE bank_connections SET aggregator = 'open_payments', provider = 'open_payments', bic = 'SWEDSESS', session_id = id::text,
                  created_at = now() - interval '2 hours'""")
      )
    body = await h.run()
    assert (h.synced(), body["selected"]) == ([], 0)
    assert (await h.row("op-pending"))["status"] == "pending"


class TestWorkerPool:
  async def test_keeps_four_companies_in_flight_and_replaces_each_one_the_moment_it_finishes(self, h: Harness) -> None:
    syncs = ManualSyncs(h)
    await h.add(fleet(6))
    run = asyncio.ensure_future(h.run())
    await wait_for(lambda: len(syncs.started) == 4)
    await asyncio.sleep(0.05)
    assert len(syncs.started) == 4
    # One finishes: exactly one more starts.
    syncs.finish(syncs.started[1])
    await wait_for(lambda: len(syncs.started) == 5)
    await asyncio.sleep(0.05)
    assert len(syncs.started) == 5
    syncs.finish_all()
    await wait_for(lambda: len(syncs.started) == 6)
    syncs.finish_all()
    assert (await run)["processed"] == 6

  async def test_does_not_let_one_slow_company_hold_the_others_back(self, h: Harness) -> None:
    syncs = ManualSyncs(h)
    await h.add(fleet(12))
    run = asyncio.ensure_future(h.run())
    await wait_for(lambda: len(syncs.started) == 4)
    slow = syncs.started[0]
    # Everything but the slow one drains through the three remaining workers.
    while len(syncs.started) < 12:
      before = len(syncs.started)
      for name in [n for n in syncs.started if n != slow]:
        syncs.finish(name)
      await wait_for(lambda before=before: len(syncs.started) > before)
    for name in [n for n in syncs.started if n != slow]:
      syncs.finish(name)
    syncs.finish(slow)
    assert (await run)["processed"] == 12

  async def test_never_syncs_two_connections_of_the_same_company_concurrently(self, h: Harness) -> None:
    syncs = ManualSyncs(h)
    await h.add(
      [
        {"id": "same-a", "company_id": company_id(901)},
        {"id": "same-b", "company_id": company_id(901)},
        {"id": "other", "company_id": company_id(902)},
      ]
    )
    run = asyncio.ensure_future(h.run())
    await wait_for(lambda: "other" in syncs.started and "same-a" in syncs.started)
    syncs.finish("other")
    # A free worker is not enough: same-b waits for same-a.
    await asyncio.sleep(0.05)
    assert "same-b" not in syncs.started
    syncs.finish("same-a")
    await wait_for(lambda: "same-b" in syncs.started)
    syncs.finish("same-b")
    assert (await run)["processed"] == 3

  async def test_isolates_one_failing_connection(self, h: Harness) -> None:
    async def impl(*args: Any) -> Any:
      if h.names[str(args[3])] == "conn-0001":
        raise RuntimeError("ASPSP 500")
      return {"imported": 0, "duplicates": 0, "errors": 0}

    h.sync_impl = impl
    await h.add(fleet(4))
    body = await h.run()
    assert {k: body[k] for k in ("processed", "completed", "totalFailed")} == {"processed": 4, "completed": 3, "totalFailed": 1}
    failed = next(r for r in body["results"] if r["connectionId"] == uid("conn-0001"))
    assert (failed["status"], failed["errors"]) == ("error", 1)


class TestSharedSyncLease:
  async def test_claims_the_lease_before_it_calls_the_bank(self, h: Harness) -> None:
    await h.add([{}])
    seen: list[Any] = []

    async def impl(*args: Any) -> Any:
      seen.append((await h.row("conn-1"))["sync_lease_until"])
      return {"imported": 0, "duplicates": 0, "errors": 0}

    h.sync_impl = impl
    await h.run()
    assert len(seen) == 1
    assert seen[0].timestamp() * 1000 > now_ms() + 14 * 60 * 1000

  async def test_stays_off_a_connection_whose_lease_another_sync_holds(self, h: Harness) -> None:
    # An agent-triggered sync, "Synka nu", or a rate-limit cooldown.
    await h.add([{"sync_lease_until": iso(now_ms() + 5 * 60 * 1000)}])
    body = await h.run()
    assert h.synced() == []
    assert {k: body[k] for k in ("coolingDown", "due", "processed")} == {"coolingDown": 1, "due": 0, "processed": 0}

  async def test_yields_when_it_loses_the_claim_to_a_sync_that_started_after_the_plan(self, h: Harness) -> None:
    await h.add([{}])

    async def claim_elsewhere() -> None:
      # After the candidate read, before the claim: someone else takes the lease.
      await h.session.execute(text("UPDATE bank_connections SET sync_lease_until = now() + interval '10 minutes' WHERE id = :id"), {"id": uid("conn-1")})

    h.capability_hook = claim_elsewhere
    body = await h.run()
    assert h.synced() == []
    assert {k: body[k] for k in ("selected", "leaseLost", "processed", "deferredByTimeBudget")} == {
      "selected": 1,
      "leaseLost": 1,
      "processed": 0,
      "deferredByTimeBudget": 0,
    }


class TestBankRateLimit:
  async def test_leaves_the_row_alone_and_cools_down_every_connection_on_the_consent(self, h: Harness) -> None:
    await h.add(
      [
        {"id": "limited", "company_id": company_id(1)},
        {"id": "sibling", "company_id": company_id(2), "last_synced_at": hours_ago(1)},
        {"id": "stranger", "company_id": company_id(3), "session_id": "sess-2", "last_synced_at": hours_ago(1)},
      ]
    )
    before = await h.row("limited")

    async def impl(*_: Any) -> Any:
      raise api_client.AspspUnavailableError(429, '{"message":"Consent daily limit 4 is exceeded"}', "rate-limited", None, {"dailyQuota": True})

    h.sync_impl = impl
    body = await h.run()
    assert (body["totalRateLimited"], body["totalFailed"]) == (1, 0)
    after = await h.row("limited")
    assert {k: after[k] for k in ("status", "error_message", "last_synced_at")} == {k: before[k] for k in ("status", "error_message", "last_synced_at")}

    def lease(name: str) -> Any:
      return h.session.execute(text("SELECT sync_lease_until FROM bank_connections WHERE id = :id"), {"id": uid(name)})

    limited = (await lease("limited")).scalar_one()
    assert limited.timestamp() * 1000 > now_ms() + 5 * HOUR_MS
    assert (await lease("sibling")).scalar_one() == limited
    assert (await lease("stranger")).scalar_one().timestamp() == 0

    # The next hourly run does not spend another refused call.
    h.sync_calls.clear()
    nxt = await h.run()
    assert h.synced() == []
    assert (nxt["coolingDown"], nxt["due"]) == (1, 0)


class TestTimeBudget:
  async def test_stops_starting_work_at_the_budget_and_leaves_the_rest_due_for_the_next_run(self, h: Harness) -> None:
    start = datetime(2026, 9, 2, 5, 0, tzinfo=UTC).timestamp() * 1000
    h.clock = start
    await h.add(fleet(6))

    async def impl(*_: Any) -> Any:
      # The first bank call eats the whole budget.
      h.clock = start + 231_000
      return {"imported": 0, "duplicates": 0, "errors": 0}

    h.sync_impl = impl
    first = await h.run()
    # The four workers were already in flight; nothing new starts.
    assert {k: first[k] for k in ("selected", "completed", "deferredByTimeBudget")} == {"selected": 6, "completed": 4, "deferredByTimeBudget": 2}
    unsynced = [r[0] for r in (await h.session.execute(text("SELECT id FROM bank_connections WHERE last_synced_at IS NULL ORDER BY id"))).all()]
    assert sorted(h.names[str(i)] for i in unsynced) == ["conn-0004", "conn-0005"]

    # Next hour: only the two left over are due.
    h.clock = start + HOUR_MS
    h.sync_impl = h._ok
    second = await h.run()
    assert {k: second[k] for k in ("due", "completed", "deferredByTimeBudget")} == {"due": 2, "completed": 2, "deferredByTimeBudget": 0}

  async def test_reports_at_the_deadline_instead_of_dying_with_a_bank_call_that_hangs(self, h: Harness) -> None:
    await h.add(fleet(2))
    hung = asyncio.Event()

    async def impl(*args: Any) -> Any:
      if h.names[str(args[3])] == "conn-0000":
        await hung.wait()
      return {"imported": 0, "duplicates": 0, "errors": 0}

    h.sync_impl = impl
    body = await h.run(report_deadline_ms=500)
    assert {k: body[k] for k in ("hitReportDeadline", "completed", "deferredByTimeBudget")} == {
      "hitReportDeadline": True,
      "completed": 1,
      "deferredByTimeBudget": 1,
    }
    # Nothing was recorded for the hung one: it is due again next run.
    assert (await h.row("conn-0000"))["last_synced_at"] is None


class TestFailureLogLevel:
  async def test_logs_an_expired_bank_session_as_a_warning_not_an_error(self, h: Harness) -> None:
    await h.add([{}])

    async def impl(*_: Any) -> Any:
      raise api_client.SessionExpiredError(401, '{"message":"Session has expired"}')

    h.sync_impl = impl
    body = await h.run()
    row = await h.row("conn-1")
    assert (row["status"], row["error_message"]) == ("expired", api_client.REAUTH_REQUIRED_MESSAGE)
    assert body["processed"] == 1
    assert not any("sync failed for connection" in line for line in h.log.errors())

  async def test_still_logs_a_genuine_sync_failure_at_error_level(self, h: Harness) -> None:
    await h.add([{}])

    async def impl(*_: Any) -> Any:
      raise RuntimeError("ASPSP 500")

    h.sync_impl = impl
    await h.run()
    assert (await h.row("conn-1"))["status"] == "error"
    assert any("sync failed for connection" in line for line in h.log.errors())


class TestTransientFailuresLeaveTheRowAlone:
  async def test_keeps_a_routing_conflict_eligible_for_the_next_run_without_changing_its_cursor_or_consent_status(self, h: Harness) -> None:
    await h.add([{"last_synced_at": hours_ago(24)}])
    before = await h.row("conn-1")

    async def impl(*_: Any) -> Any:
      raise CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")

    h.sync_impl = impl
    body = await h.run()
    assert (body["processed"], body["totalFailed"]) == (1, 1)
    after = await h.row("conn-1")
    assert {k: after[k] for k in ("status", "last_synced_at", "error_message")} == {
      "status": "active",
      "last_synced_at": before["last_synced_at"],
      "error_message": None,
    }

  async def test_stores_the_account_selection_advice_on_a_route_the_guard_cannot_resolve_keeping_the_row_active(self, h: Harness) -> None:
    await h.add([{"last_synced_at": hours_ago(24)}])
    before = await h.row("conn-1")

    async def impl(*_: Any) -> Any:
      raise CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "PT409")

    h.sync_impl = impl
    body = await h.run()
    assert (body["processed"], body["totalFailed"]) == (1, 1)
    after = await h.row("conn-1")
    assert {k: after[k] for k in ("status", "last_synced_at", "error_message")} == {
      "status": "active",
      "last_synced_at": before["last_synced_at"],
      "error_message": BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE,
    }

  async def test_clears_the_stored_advice_on_the_next_successful_sync(self, h: Harness) -> None:
    await h.add([{"last_synced_at": hours_ago(24), "error_message": BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE}])
    await h.run()
    row = await h.row("conn-1")
    assert (row["status"], row["error_message"]) == ("active", None)

  async def test_does_not_park_a_connection_in_error_when_the_connector_hop_fails(self, h: Harness) -> None:
    await h.add([{}])
    before = await h.row("conn-1")

    async def impl(*_: Any) -> Any:
      raise api_client.ConnectorSyncError(200, "CONNECTOR_BAD_SHAPE", '{"transactions":[]}', ["transactions.0.amount: Invalid input"])

    h.sync_impl = impl
    body = await h.run()
    after = await h.row("conn-1")
    assert {k: after[k] for k in ("status", "error_message", "last_synced_at")} == {k: before[k] for k in ("status", "error_message", "last_synced_at")}
    assert body["processed"] == 1
    assert not any("sync failed for connection" in line for line in h.log.errors())

  async def test_does_not_park_a_connection_in_error_when_the_bank_is_refusing_right_now(self, h: Harness) -> None:
    await h.add([{}])
    before = await h.row("conn-1")

    async def impl(*_: Any) -> Any:
      raise api_client.AspspUnavailableError(400, '{"error":"ASPSP_ERROR"}', "window-already-accepted", "2026-08-28")

    h.sync_impl = impl
    await h.run()
    after = await h.row("conn-1")
    assert {k: after[k] for k in ("status", "error_message", "last_synced_at")} == {k: before[k] for k in ("status", "error_message", "last_synced_at")}
    assert not any("sync failed for connection" in line for line in h.log.errors())

  async def test_does_not_park_a_connection_in_error_when_the_bank_call_times_out(self, h: Harness) -> None:
    await h.add([{"last_synced_at": hours_ago(24)}])
    before = await h.row("conn-1")
    failures: list[Any] = []

    async def emit(evt: Any, **_: Any) -> None:
      failures.append(evt)

    h.monkeypatch.setattr(event_bus, "emit", emit)

    async def impl(*_: Any) -> Any:
      raise abort_error()

    h.sync_impl = impl
    body = await h.run()
    assert (body["processed"], body["totalFailed"]) == (1, 1)
    after = await h.row("conn-1")
    assert {k: after[k] for k in ("status", "last_synced_at", "error_message")} == {
      "status": "active",
      "last_synced_at": before["last_synced_at"],
      "error_message": None,
    }
    [failure] = failures
    assert failure.type == "bank_connection.sync_failed"
    assert (failure.payload.connection_id, failure.payload.status, failure.payload.trigger) == (uid("conn-1"), "active", "cron")
    assert not any("sync failed for connection" in line for line in h.log.errors())


class TestTransactionSynced:
  """event_log and the inbox bank match react to transaction.synced; the cron is how most Enable Banking rows arrive."""

  def importing(self, h: Harness, ids: dict[str, list[str]]) -> None:
    async def impl(*args: Any) -> Any:
      stored = ids[h.names[str(args[3])]]
      return {"imported": len(stored), "duplicates": 1, "errors": 0, "transactionIds": stored}

    h.sync_impl = impl

  async def test_announces_the_rows_an_import_stored_once_with_the_connection_owner_and_its_company(self, h: Harness) -> None:
    await h.add([{"company_id": company_id(1)}])
    new = [await h.store(name, company_id(1)) for name in ("tx-1", "tx-2")]
    await h.store("tx-older", company_id(1))
    self.importing(h, {"conn-1": new})
    bodies: list[Any] = []

    async def run() -> None:
      bodies.append(await h.run())

    [payload] = await h.announced(run)
    assert (bodies[0]["completed"], bodies[0]["totalImported"]) == (1, 2)
    assert sorted(t["id"] for t in payload.transactions) == sorted(new)
    assert (payload.user_id, payload.company_id) == (h.user, company_id(1))

  async def test_announces_nothing_for_a_sync_that_stored_no_new_row(self, h: Harness) -> None:
    await h.add([{"company_id": company_id(1)}])
    await h.store("tx-older", company_id(1))
    self.importing(h, {"conn-1": []})
    assert await h.announced(h.run) == []

  async def test_announces_each_company_its_own_rows(self, h: Harness) -> None:
    await h.add([{"id": "conn-a", "company_id": company_id(1)}, {"id": "conn-b", "company_id": company_id(2)}])
    a, b = await h.store("tx-a", company_id(1)), await h.store("tx-b", company_id(2))
    self.importing(h, {"conn-a": [a], "conn-b": [b]})
    payloads = await h.announced(h.run)
    assert sorted((p.company_id, [t["id"] for t in p.transactions]) for p in payloads) == [(company_id(1), [a]), (company_id(2), [b])]


class TestSunset:
  async def test_plans_every_connection_into_the_sunset_bucket_and_calls_nobody_once_the_deadline_has_passed(self, h: Harness) -> None:
    h.monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2026-01-01")
    await h.add(fleet(5))
    before = await h.row("conn-0000")
    body = await h.run()
    assert h.synced() == []
    assert await h.row("conn-0000") == before
    expected = {"sunset": 5, "eligible": 0, "due": 0, "selected": 0, "processed": 0, "providerUnavailable": False}
    assert {k: body[k] for k in expected} == expected

  async def test_runs_as_before_while_the_deadline_is_ahead(self, h: Harness) -> None:
    h.monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2099-01-01")
    await h.add(fleet(2))
    body = await h.run()
    assert len(h.sync_calls) == 2
    assert (body["sunset"], body["processed"], body["completed"]) == (0, 2, 2)


class TestCircuitBreaker:
  """Enable Banking gone early: the application's credentials refused, not one consent."""

  def one_company(self, count: int) -> list[dict[str, Any]]:
    """Serialised: one company, so the pool tries one connection at a time."""
    return [{"id": f"conn-{i:04d}", "company_id": company_id(1), "last_synced_at": hours_ago(30 + i)} for i in range(count)]

  async def test_stops_the_run_after_the_first_two_connections_were_refused_writing_nothing_on_any_row(self, h: Harness) -> None:
    await h.add(self.one_company(12))

    async def impl(*_: Any) -> Any:
      raise api_client.ProviderCredentialError(401, '{"error":"Unauthorized"}')

    h.sync_impl = impl
    body = await h.run()
    assert len(h.sync_calls) == 2
    expected = {
      "providerUnavailable": True,
      "credentialFailures": 2,
      "skippedByCircuit": 10,
      "deferredByTimeBudget": 0,
      "processed": 2,
      "totalFailed": 2,
    }
    assert {k: body[k] for k in expected} == expected
    # No error_message, no status flip on any connection: only the two lease claims.
    rows = [await h.row(f"conn-{i:04d}") for i in range(12)]
    assert {(r["status"], r["error_message"]) for r in rows} == {("active", None)}
    assert sum(1 for r in rows if r["sync_lease_until"] > datetime.now(UTC)) == 2
    # One error line for the run and no per-connection error lines.
    [line] = h.log.errors()
    assert "run stopped" in line

  async def test_does_not_trip_on_dead_consents(self, h: Harness) -> None:
    await h.add(fleet(6))

    async def impl(*_: Any) -> Any:
      raise api_client.SessionExpiredError(401, '{"error":"CLOSED_SESSION"}')

    h.sync_impl = impl
    body = await h.run()
    assert len(h.sync_calls) == 6
    expected = {"providerUnavailable": False, "credentialFailures": 0, "skippedByCircuit": 0, "totalExpired": 6}
    assert {k: body[k] for k in expected} == expected
    rows = [await h.row(f"conn-{i:04d}") for i in range(6)]
    assert {(r["status"], r["error_message"]) for r in rows} == {("expired", api_client.REAUTH_REQUIRED_MESSAGE)}

  async def test_keeps_going_when_only_one_of_the_first_two_connections_was_refused(self, h: Harness) -> None:
    await h.add(self.one_company(4))

    async def impl(*_: Any) -> Any:
      if len(h.sync_calls) == 1:
        raise api_client.ProviderCredentialError(403, "Forbidden")
      return {"imported": 1, "duplicates": 0, "errors": 0}

    h.sync_impl = impl
    body = await h.run()
    assert len(h.sync_calls) == 4
    expected = {"providerUnavailable": False, "credentialFailures": 1, "skippedByCircuit": 0, "processed": 4, "completed": 3}
    assert {k: body[k] for k in expected} == expected
    # The refused connection kept its row as it was.
    refused = await h.row(h.synced()[0])
    assert (refused["status"], refused["error_message"]) == ("active", None)


class TestIncrementalLookback:
  NOW = datetime(2026, 9, 2, 5, 0, tzinfo=UTC).timestamp() * 1000

  def iso_date(self, ms_ago: float) -> str:
    return datetime.fromtimestamp((self.NOW - ms_ago) / 1000, UTC).date().isoformat()

  def synced_days_ago(self, days: float) -> str:
    return iso(self.NOW - days * DAY_MS)

  async def test_uses_the_7_day_window_when_the_connection_synced_yesterday(self, h: Harness) -> None:
    h.clock = self.NOW
    await h.add([{"last_synced_at": self.synced_days_ago(1)}])
    await h.run()
    assert len(h.sync_calls) == 1
    call = h.sync_calls[0]
    assert call[2] == self.iso_date(7 * DAY_MS)
    assert "strategy" not in call[5]

  async def test_widens_the_window_to_cover_a_gap_since_the_last_sync(self, h: Harness) -> None:
    h.clock = self.NOW
    await h.add([{"last_synced_at": self.synced_days_ago(20)}])
    await h.run()
    assert h.sync_calls[0][2] == self.iso_date(21 * DAY_MS)

  async def test_asks_for_the_deepest_history_the_bank_serves_on_a_gap_of_a_month_or_more(self, h: Harness) -> None:
    h.clock = self.NOW
    await h.add([{"last_synced_at": self.synced_days_ago(40)}])
    await h.run()
    assert h.sync_calls[0][2] == self.iso_date(41 * DAY_MS)
    assert h.sync_calls[0][5]["strategy"] == "longest"

  async def test_caps_the_widened_window_at_90_days(self, h: Harness) -> None:
    h.clock = self.NOW
    await h.add([{"last_synced_at": self.synced_days_ago(200)}])
    await h.run()
    assert h.sync_calls[0][2] == self.iso_date(90 * DAY_MS)

  async def test_takes_90_days_while_the_first_import_is_still_owed_whatever_the_last_manual_sync(self, h: Harness) -> None:
    h.clock = self.NOW
    await h.add([{"initial_sync_completed_at": None, "last_synced_at": self.synced_days_ago(1)}])
    await h.run()
    assert h.sync_calls[0][2] == self.iso_date(90 * DAY_MS)
    assert h.sync_calls[0][5]["strategy"] == "longest"

  async def test_starts_an_owed_first_import_at_the_date_saved_with_the_account_selection(self, h: Harness) -> None:
    # The user picked the fiscal year's start; the inline import never ran.
    h.clock = self.NOW
    await h.add([{"initial_sync_completed_at": None, "initial_sync_requested_from": "2026-01-01"}])
    await h.run()
    assert h.sync_calls[0][2] == "2026-01-01"
    assert h.sync_calls[0][5]["strategy"] == "longest"
