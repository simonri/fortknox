"""What the port does where one AsyncSession cannot do what index.ts did (docs/port/DECISIONS.md, banking.api.03):

- PATCH /accounts' 60 s race bounds the account syncs only (Promise.race([syncPromise, timeoutPromise])): the sweep and
  persistBankSyncResult after it are not cut off. A lost race answers 200 with INITIAL_SYNC_TIMEOUT, rolls the
  cancelled syncs back (a cancellation inside a statement invalidates the connection) and queues the same syncs as the
  open_banking.continue_initial_backfill job, which runs them to the end as the TS's orphaned syncPromise did.
- POST /sync commits its courtesy lease hold before the bank is called, as the TS's own write was committed.
- The accounts of a connection sync in order, and, as under Promise.all, every account runs when one fails; the first
  error answers, the other accounts' imports stand.
"""

import asyncio
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.integrations import endpoints
from api.integrations.registry import extension_registry
from api.models.user import User
from api.open_banking import extension, jobs, sync
from api.open_banking import sync_lease as lease
from api.open_banking.api_client import SYNC_FAILED_MESSAGE
from api.open_banking.initial_sync_error import classify_initial_sync_error
from api.open_banking.sync_all import CONTINUE_INITIAL_BACKFILL_ACTOR
from api.open_banking.trigger_sync import trigger_connection_sync
from api.tests.banking.conftest import insert_transaction
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_accounts_route import Harness, sync_result
from api.worker._encoder import JSONEncoder
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SYNC = route("POST", "/sync")


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> Harness:
  return Harness(monkeypatch, session, company, user)


def enqueued(manager: Any, actor: str) -> list[tuple[Any, ...]]:
  """The args of `actor`'s jobs on the request's JobQueueManager, through the worker's encoder as the flush sends them."""
  encoder = JSONEncoder()
  return [tuple(encoder.decode(encoder.encode({"a": list(args)}))["a"]) for name, args, _kwargs, _delay in manager._enqueued_jobs if name == actor]


async def _tx_count(session: AsyncSession, connection_id: str) -> int:
  return (await session.execute(text("SELECT count(*) FROM transactions WHERE bank_connection_id = :b"), {"b": connection_id})).scalar_one()


class TestInitialBackfillRace:
  @pytest.fixture(autouse=True)
  def _short_race(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension, "INITIAL_SYNC_TIMEOUT_S", 0.05)

  async def test_a_lost_race_answers_initial_sync_timeout_and_queues_the_syncs_to_run_to_the_end(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, job_queue_manager: Any
  ) -> None:
    async def slow_sync(sync_session: AsyncSession, company_id: str, user_id: str, conn: str, *_rest: Any) -> Any:
      await insert_transaction(sync_session, UUID(company_id), UUID(user_id), bank_connection_id=UUID(conn))
      await asyncio.sleep(5)

    monkeypatch.setattr(sync, "sync_account_transactions", slow_sync)
    connection_id = await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    user_id = str(h.user.id)
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 90})
    assert res.status_code == 200
    body = body_of(res)
    assert body["success"] is True
    assert body["initial_sync_error"] == "initial_sync_timeout"
    assert "initial_sync" not in body
    # The sweep and persistBankSyncResult never ran, as when the TS's race was lost: the cron still backfills.
    assert h.persist_calls == []
    assert h.selection_receipts[0]["status"] == "active"
    [job] = enqueued(job_queue_manager, CONTINUE_INITIAL_BACKFILL_ACTOR)
    job_company, job_user, job_connection, accounts, from_date, to_date, options = job
    assert (job_company, job_user, job_connection) == (str(h.company), user_id, connection_id)
    assert [a["uid"] for a in accounts] == ["acc-1"]
    assert from_date < to_date
    assert options == {"strategy": "longest", "bankName": "Test bank"}
    assert any("Inline initial backfill failed" in message and fields["error"] == "initial_sync_timeout" for message, fields in h.log.calls["error"])
    # Cancelled between statements: the account's savepoint undid its import, and nothing else was rolled back (the
    # session keeps its state, the ORM user included).
    assert await _tx_count(h.session, connection_id) == 0
    assert (await h.session.execute(text("SELECT count(*) FROM bank_connections WHERE id = :id"), {"id": connection_id})).scalar_one() == 1
    assert str(h.user.id) == user_id

  async def test_a_race_lost_inside_a_statement_leaves_the_request_session_usable(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, job_queue_manager: Any
  ) -> None:
    async def sync_in_a_statement(sync_session: AsyncSession, *_args: Any) -> Any:
      await sync_session.execute(text("SELECT pg_sleep(2)"))

    monkeypatch.setattr(sync, "sync_account_transactions", sync_in_a_statement)
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    assert body_of(res)["initial_sync_error"] == "initial_sync_timeout"
    # The cancelled statement invalidated the connection; the rollback hands the session a fresh one, so the
    # dispatcher's commit after the handler does not fail.
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
    await session.commit()
    assert len(enqueued(job_queue_manager, CONTINUE_INITIAL_BACKFILL_ACTOR)) == 1

  @pytest.mark.parametrize(("raised", "message"), [(TimeoutError(), "This operation was aborted"), (TimeoutError("read timed out"), "read timed out")])
  async def test_a_bank_read_that_times_out_by_itself_is_a_failure_not_a_lost_race(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, job_queue_manager: Any, raised: TimeoutError, message: str
  ) -> None:
    async def timed_out_read(*_args: Any) -> Any:
      raise raised

    monkeypatch.setattr(extension, "INITIAL_SYNC_TIMEOUT_S", 60.0)
    monkeypatch.setattr(sync, "sync_account_transactions", timed_out_read)
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    assert body_of(res)["initial_sync_error"] == message
    assert classify_initial_sync_error(message) == "failed"
    assert h.persist_calls == []
    # Nothing keeps running: no second backfill is queued.
    assert enqueued(job_queue_manager, CONTINUE_INITIAL_BACKFILL_ACTOR) == []

  async def test_the_race_does_not_cut_off_the_persist_after_the_syncs(self, h: Harness, monkeypatch: pytest.MonkeyPatch, job_queue_manager: Any) -> None:
    from api.transactions import bank_sync

    h.sync_result = sync_result(imported=3, returnedMinBookingDate="2026-02-01", returnedMaxBookingDate="2026-05-13")
    fake_persist = bank_sync.persist_bank_sync_result_rpc

    async def slow_persist(*args: Any) -> Any:
      await asyncio.sleep(0.2)
      return await fake_persist(*args)

    monkeypatch.setattr(bank_sync, "persist_bank_sync_result_rpc", slow_persist)
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    body = body_of(res)
    assert body["initial_sync"]["imported"] == 3
    assert "initial_sync_error" not in body
    assert len(h.persist_calls) == 1
    assert enqueued(job_queue_manager, CONTINUE_INITIAL_BACKFILL_ACTOR) == []

  async def test_a_race_lost_inside_a_statement_still_answers_200_through_the_dispatcher(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient
  ) -> None:
    async def sync_in_a_statement(sync_session: AsyncSession, *_args: Any) -> Any:
      await sync_session.execute(text("SELECT pg_sleep(2)"))

    async def allowed(*_args: Any) -> None:
      return None

    monkeypatch.setattr(sync, "sync_account_transactions", sync_in_a_statement)
    # The dispatcher's paywall, as the TS suites mocked requireCapability.
    monkeypatch.setattr(endpoints, "require_capability", allowed)
    registered = extension_registry.get("enable-banking")
    if registered is None:
      extension_registry.register(extension.enable_banking_extension)
    try:
      connection_id = await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
      response = await client.patch("/extensions/ext/enable-banking/accounts", json={"connection_id": connection_id, "enabled_uids": ["acc-1"]})
    finally:
      if registered is None:
        extension_registry.unregister("enable-banking")
    # The rollback that recovers the invalidated connection must not leave the dispatcher reading an expired user.
    assert response.status_code == 200
    assert response.json()["initial_sync_error"] == "initial_sync_timeout"


class TestContinueInitialBackfill:
  async def test_runs_every_account_commits_the_imports_swallows_the_failure_and_persists_nothing(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
  ) -> None:
    connection_id = await h.connection(status="active", accounts_data=[])
    calls: list[str] = []

    async def sync_one(sync_session: AsyncSession, company_id: str, user_id: str, conn: str, account: dict[str, Any], *_rest: Any) -> Any:
      calls.append(account["uid"])
      await insert_transaction(sync_session, UUID(company_id), UUID(user_id), bank_connection_id=UUID(conn))
      if account["uid"] == "acc-1":
        raise RuntimeError("ASPSP 500")
      return sync_result(imported=1)

    monkeypatch.setattr(sync, "sync_account_transactions", sync_one)
    accounts = [{"uid": "acc-1"}, {"uid": "acc-2"}]
    await jobs.continue_initial_backfill(session, str(h.company), str(h.user.id), connection_id, accounts, "2026-01-01", "2026-05-01", {"strategy": "longest"})
    assert calls == ["acc-1", "acc-2"]
    # acc-1's own write rolled back to its savepoint; acc-2's import stands.
    assert await _tx_count(session, connection_id) == 1
    assert h.persist_calls == []


class TestManualSync:
  async def _connection(self, h: Harness, accounts: list[dict[str, Any]]) -> str:
    return await h.connection(status="active", accounts_data=accounts)

  async def _sync(self, h: Harness, connection_id: str) -> Any:
    ctx, h.log, h.emit = make_ctx(h.session, h.company, h.user.id)
    return await SYNC(make_request("POST", "/sync", {"connection_id": connection_id, "days_back": 7}), ctx)

  async def test_commits_the_courtesy_lease_hold_before_the_bank_is_called(self, h: Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    connection_id = await self._connection(h, [{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    h.sync_result = sync_result()
    real_hold, real_commit = lease.hold_sync_lease, session.commit

    async def hold(*args: Any) -> None:
      h.order.append("hold")
      await real_hold(*args)

    async def commit() -> None:
      h.order.append("commit")
      await real_commit()

    monkeypatch.setattr(lease, "hold_sync_lease", hold)
    monkeypatch.setattr(session, "commit", commit)
    res = await self._sync(h, connection_id)
    assert res.status_code == 200
    # The hold is committed (the cron's and the agent's claims see it, and the row lock is released) before the sync.
    assert h.order[:3] == ["hold", "commit", "sync"]

  async def test_syncs_every_account_when_one_fails_and_answers_with_the_first_error(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
  ) -> None:
    connection_id = await self._connection(
      h,
      [
        {"uid": "acc-1", "currency": "SEK", "enabled": True},
        {"uid": "acc-2", "currency": "SEK", "enabled": True},
        {"uid": "acc-3", "currency": "SEK", "enabled": True},
      ],
    )
    calls: list[str] = []

    async def sync_one(sync_session: AsyncSession, company_id: str, user_id: str, conn: str, account: dict[str, Any], *_rest: Any) -> Any:
      calls.append(account["uid"])
      await insert_transaction(sync_session, UUID(company_id), UUID(user_id), bank_connection_id=UUID(conn))
      if account["uid"] in ("acc-1", "acc-2"):
        raise RuntimeError(f"{account['uid']} failed")
      return sync_result(imported=1)

    monkeypatch.setattr(sync, "sync_account_transactions", sync_one)
    res = await self._sync(h, connection_id)
    assert res.status_code == 500
    assert body_of(res) == {"error": SYNC_FAILED_MESSAGE}
    assert calls == ["acc-1", "acc-2", "acc-3"]
    # The first error by account order answers.
    [(message, fields)] = [(m, f) for m, f in h.log.calls["error"] if m == "[enable-banking] Sync handler error"]
    assert fields["message"] == "acc-1 failed"
    # acc-3's import stands; the failed accounts' own writes rolled back to their savepoints.
    assert await _tx_count(session, connection_id) == 1


async def test_the_extension_registers_the_trigger_connection_sync_service() -> None:
  assert extension.enable_banking_extension.services == {"triggerConnectionSync": trigger_connection_sync}
