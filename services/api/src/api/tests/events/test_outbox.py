"""Ports of src/lib/events/__tests__/outbox-dispatcher.test.ts, src/lib/events/__tests__/outbox.test.ts and
src/app/api/events/dispatch/cron/__tests__/route.test.ts.

The TS answered the dispatcher's RPCs from a queue of canned results; here the outbox and its deliveries are real rows
and the ported RPCs (api.events.repository) run against them. Where a case was about an RPC's arguments or a failing
RPC, the repository function is wrapped (or replaced) to record its calls or raise a driver error with a SQLSTATE.
The consumer the dispatcher can run is a stand-in webhooks consumer, as the TS mocked ASYNC_EVENT_CONSUMERS.
"""

import asyncio
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.events import jobs, outbox, outbox_dispatcher, repository
from api.events.bus import EventBus, ShadowDelivery
from api.events.consumers import ConsumerEvent, EventConsumerContext, event_consumer
from api.events.outbox_dispatcher import (
  DISPATCH_BATCH_SIZE,
  DISPATCH_BUDGET_MS,
  DISPATCH_LEASE_SECONDS,
  DISPATCH_MAX_ATTEMPTS,
  HANDLER_TIMEOUT_MS,
  OutboxError,
  dispatch_event_outbox,
  is_outbox_not_deployed,
  retry_after_seconds,
)
from api.events.types import SupplierInvoiceRegistered, event
from api.settings import settings
from api.tests.events.conftest import LogCapture, capture_log
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW_MS = datetime(2026, 10, 17, 10, 0, tzinfo=UTC).timestamp() * 1000


class PgError(Exception):
  """A driver error carrying a SQLSTATE, as asyncpg's PostgresError does."""

  def __init__(self, sqlstate: str, message: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


class Handle:
  """The stand-in webhooks consumer's handle(): records (event, ctx), runs `effect` per call."""

  def __init__(self) -> None:
    self.calls: list[tuple[ConsumerEvent, EventConsumerContext]] = []
    self.effect: Callable[[ConsumerEvent], Any] | None = None

  async def __call__(self, ev: ConsumerEvent, ctx: EventConsumerContext, session: Any) -> None:
    self.calls.append((ev, ctx))
    if self.effect is not None:
      result = self.effect(ev)
      if asyncio.iscoroutine(result):
        await result


class Calls:
  """Wrap the repository's RPC functions to record (name, kwargs) in call order."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.fail: dict[str, Exception] = {}
    for name in ("claim_event_deliveries", "complete_event_deliveries", "fail_event_delivery"):
      monkeypatch.setattr(repository, name, self._wrap(name, getattr(repository, name)))

  def _wrap(self, name: str, fn: Any) -> Any:
    async def wrapped(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
      if name == "complete_event_deliveries":
        kwargs = {"outbox_ids": list(args[0]), "consumer_ids": list(args[1]), "attempts": list(args[2])}
        args = ()
      self.calls.append((name, kwargs))
      if name in self.fail:
        raise self.fail[name]
      return await fn(session, *args, **kwargs)

    return wrapped

  def names(self) -> list[str]:
    return [name for name, _ in self.calls]


@pytest.fixture
def shadow(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", "shadow")


@pytest.fixture
def handle(monkeypatch: pytest.MonkeyPatch) -> Handle:
  stand_in = Handle()
  consumer = event_consumer(id="webhooks", owner="platform", event_types=["invoice.created", "invoice.sent"], handle=stand_in)
  monkeypatch.setattr(outbox_dispatcher, "ASYNC_EVENT_CONSUMERS", (consumer,))
  return stand_in


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> Calls:
  return Calls(monkeypatch)


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogCapture:
  return capture_log(monkeypatch, outbox_dispatcher)


async def enqueue(
  session: AsyncSession,
  consumers: dict[str, str | None],
  *,
  attempts: int = 0,
  created_at: str = "2026-10-17T09:59:58Z",
  event_type: str = "invoice.created",
  payload: Any = None,
) -> int:
  """One outbox event with a delivery per consumer (its inline result), the deliveries at `attempts` claims already."""
  outbox_id = await repository.enqueue_event(
    session,
    event_type=event_type,
    company_id=None,
    payload=payload if payload is not None else {},
    consumer_ids=list(consumers),
    inline_results={k: v for k, v in consumers.items() if v is not None},
  )
  assert outbox_id is not None
  await session.execute(text("UPDATE event_outbox SET created_at = :at WHERE id = :id"), {"at": datetime.fromisoformat(created_at), "id": outbox_id})
  if attempts:
    await session.execute(text("UPDATE event_deliveries SET attempts = :a WHERE outbox_id = :id"), {"a": attempts, "id": outbox_id})
  return outbox_id


async def statuses(session: AsyncSession, outbox_id: int) -> dict[str, tuple[str, int, str | None]]:
  rows = (await session.execute(text("SELECT consumer_id, status, attempts, last_error FROM event_deliveries WHERE outbox_id = :id"), {"id": outbox_id})).all()
  return {row.consumer_id: (row.status, row.attempts, row.last_error) for row in rows}


def summary_dict(**over: Any) -> dict[str, Any]:
  return {
    "mode": "shadow",
    "batches": 0,
    "claimed": 0,
    "completed": 0,
    "ran": 0,
    "retried": 0,
    "dead": 0,
    "deadOnLeaseExpiry": 0,
    "oldestAgeMs": None,
    "notDeployed": False,
  } | over


@pytest_asyncio.fixture(autouse=True)
async def _empty_outbox(session: AsyncSession) -> None:
  # Every case starts from an empty outbox (inside the session's rolled-back transaction).
  await session.execute(text("DELETE FROM event_outbox"))


class TestDispatchEventOutbox:
  @pytest.mark.asyncio
  async def test_makes_no_database_call_with_the_mode_off(self, session: AsyncSession, rpc: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", None, raising=False)
    reads: list[Any] = []
    monkeypatch.setattr(repository, "deliveries_on_last_attempt", lambda *a, **k: reads.append(a))
    summary = await dispatch_event_outbox(session)
    assert rpc.calls == []
    assert reads == []
    assert summary.to_dict() == summary_dict(mode="off")

  @pytest.mark.asyncio
  async def test_claims_then_marks_every_claimed_delivery_done_with_its_attempt_running_nothing(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle
  ) -> None:
    one = await enqueue(session, {"webhooks": "ok"}, created_at="2026-10-17T09:59:58Z")
    two = await enqueue(session, {"attest-notify": "ok"}, attempts=2, created_at="2026-10-17T09:59:30Z")

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert rpc.calls == [
      ("claim_event_deliveries", {"limit": DISPATCH_BATCH_SIZE, "lease_seconds": DISPATCH_LEASE_SECONDS, "max_attempts": DISPATCH_MAX_ATTEMPTS}),
      ("complete_event_deliveries", {"outbox_ids": [one, two], "consumer_ids": ["webhooks", "attest-notify"], "attempts": [1, 3]}),
    ]
    assert summary.to_dict() == summary_dict(batches=1, claimed=2, completed=2, oldestAgeMs=30_000)
    assert handle.calls == []
    assert (await statuses(session, two))["attest-notify"][:2] == ("done", 3)

  @pytest.mark.asyncio
  async def test_claims_again_while_a_claim_comes_back_full_and_stops_at_a_short_one(self, session: AsyncSession, shadow: None, rpc: Calls) -> None:
    for _ in range(3):
      await enqueue(session, {"webhooks": "ok"})
    summary = await dispatch_event_outbox(session, batch_size=2, now=lambda: NOW_MS)
    assert len(rpc.calls) == 4
    assert (summary.batches, summary.claimed, summary.completed) == (2, 3, 3)

  @pytest.mark.asyncio
  async def test_stops_at_max_batches_the_kick_makes_one_round_trip(self, session: AsyncSession, shadow: None, rpc: Calls) -> None:
    for _ in range(2):
      await enqueue(session, {"webhooks": "ok"})
    summary = await dispatch_event_outbox(session, batch_size=1, max_batches=1, now=lambda: NOW_MS)
    assert len(rpc.calls) == 2
    assert summary.batches == 1

  @pytest.mark.asyncio
  async def test_stops_when_the_budget_is_spent(self, session: AsyncSession, shadow: None, rpc: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(2):
      await enqueue(session, {"webhooks": "ok"})
    clock = [NOW_MS]
    claim = repository.claim_event_deliveries

    async def slow_claim(*args: Any, **kwargs: Any) -> Any:
      clock[0] += 30_000
      return await claim(*args, **kwargs)

    monkeypatch.setattr(repository, "claim_event_deliveries", slow_claim)
    summary = await dispatch_event_outbox(session, batch_size=1, budget_ms=25_000, now=lambda: clock[0])
    assert summary.batches == 1

  @pytest.mark.asyncio
  async def test_claims_nothing_more_and_completes_nothing_after_an_empty_claim(self, session: AsyncSession, shadow: None, rpc: Calls) -> None:
    summary = await dispatch_event_outbox(session)
    assert len(rpc.calls) == 1
    assert (summary.batches, summary.claimed, summary.completed, summary.oldest_age_ms) == (1, 0, 0, None)

  @pytest.mark.asyncio
  async def test_reports_an_outbox_not_deployed_yet_instead_of_failing(self, session: AsyncSession, shadow: None, rpc: Calls) -> None:
    rpc.fail["claim_event_deliveries"] = PgError("42883", "function claim_event_deliveries does not exist")
    summary = await dispatch_event_outbox(session)
    assert (summary.not_deployed, summary.batches, summary.claimed) == (True, 0, 0)

  @pytest.mark.asyncio
  async def test_raises_on_any_other_claim_or_completion_failure(self, session: AsyncSession, shadow: None, rpc: Calls) -> None:
    rpc.fail["claim_event_deliveries"] = PgError("57014", "canceling statement due to statement timeout")
    with pytest.raises(OutboxError):
      await dispatch_event_outbox(session)

    del rpc.fail["claim_event_deliveries"]
    await enqueue(session, {"webhooks": "ok"})
    rpc.fail["complete_event_deliveries"] = PgError("XX000", "boom")
    with pytest.raises(OutboxError) as raised:
      await dispatch_event_outbox(session)
    assert raised.value.code == "XX000"


class TestDeferredDeliveries:
  """Deliveries the bus deferred (step E3)."""

  @pytest.mark.asyncio
  async def test_runs_the_webhooks_consumer_with_the_event_the_session_and_the_outbox_id_then_marks_it_done(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle
  ) -> None:
    outbox_id = await enqueue(session, {"webhooks": "deferred"}, payload={"companyId": "c1", "n": 1})

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert len(handle.calls) == 1
    ev, ctx = handle.calls[0]
    assert (ev.type, ev.payload) == ("invoice.created", {"companyId": "c1", "n": 1})
    assert ctx.consumer_id == "webhooks"
    assert ctx.outbox is not None
    assert (ctx.outbox.outbox_id, ctx.outbox.attempt, ctx.outbox.session) == (outbox_id, 1, session)
    assert rpc.calls[1] == ("complete_event_deliveries", {"outbox_ids": [outbox_id], "consumer_ids": ["webhooks"], "attempts": [1]})
    assert (summary.claimed, summary.completed, summary.ran, summary.retried, summary.dead) == (1, 1, 1, 0, 0)

  @pytest.mark.asyncio
  async def test_never_runs_a_consumer_for_a_delivery_that_ran_inline_whatever_its_consumer(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle
  ) -> None:
    for inline in ("ok", "failed", "not_subscribed", None):
      await enqueue(session, {"webhooks": inline})
    await enqueue(session, {"attest-notify": "ok"})

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert handle.calls == []
    assert rpc.names() == ["claim_event_deliveries", "complete_event_deliveries"]
    assert (summary.completed, summary.ran) == (5, 0)

  @pytest.mark.asyncio
  async def test_runs_only_the_deferred_deliveries_of_a_mixed_batch_and_completes_them_with_the_shadow_ones(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle
  ) -> None:
    first = await enqueue(session, {"attest-notify": "ok", "webhooks": "deferred"})
    await session.execute(text("UPDATE event_deliveries SET attempts = 1 WHERE outbox_id = :id AND consumer_id = 'webhooks'"), {"id": first})
    second = await enqueue(session, {"webhooks": "ok"})

    await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert len(handle.calls) == 1
    outbox_ctx = handle.calls[0][1].outbox
    assert outbox_ctx is not None
    assert (outbox_ctx.outbox_id, outbox_ctx.attempt) == (first, 2)
    assert rpc.calls[1] == (
      "complete_event_deliveries",
      {"outbox_ids": [first, second, first], "consumer_ids": ["attest-notify", "webhooks", "webhooks"], "attempts": [1, 1, 2]},
    )

  @pytest.mark.asyncio
  async def test_fails_a_delivery_whose_consumer_raised_back_to_pending_after_a_doubling_backoff(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle, log: LogCapture
  ) -> None:
    def boom(_: ConsumerEvent) -> None:
      raise RuntimeError("webhook fanout insert failed: deadlock detected (40P01)")

    handle.effect = boom
    outbox_id = await enqueue(session, {"webhooks": "deferred"}, attempts=2)

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert rpc.calls[1] == (
      "fail_event_delivery",
      {
        "outbox_id": outbox_id,
        "consumer_id": "webhooks",
        "attempt": 3,
        "error": "webhook fanout insert failed: deadlock detected (40P01)",
        "retry_after_seconds": 120,
        "max_attempts": DISPATCH_MAX_ATTEMPTS,
      },
    )
    # Nothing succeeded, so nothing to complete.
    assert "complete_event_deliveries" not in rpc.names()
    assert (summary.ran, summary.completed, summary.retried, summary.dead) == (1, 0, 1, 0)
    [warned] = log.at("warn")
    assert warned["msg"] == "event outbox delivery failed; retried after backoff"
    assert (warned["outboxId"], warned["consumerId"], warned["attempt"], warned["status"]) == (outbox_id, "webhooks", 3, "pending")
    assert (await statuses(session, outbox_id))["webhooks"][0] == "pending"

  @pytest.mark.asyncio
  async def test_reports_a_delivery_dead_once_its_last_attempt_failed_and_logs_it_as_an_error(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle, log: LogCapture
  ) -> None:
    handle.effect = lambda _: (_ for _ in ()).throw(RuntimeError("still down"))
    outbox_id = await enqueue(session, {"webhooks": "deferred"}, attempts=DISPATCH_MAX_ATTEMPTS - 1)

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert rpc.calls[1][1]["attempt"] == DISPATCH_MAX_ATTEMPTS
    assert rpc.calls[1][1]["max_attempts"] == DISPATCH_MAX_ATTEMPTS
    assert (summary.retried, summary.dead) == (0, 1)
    [error] = log.at("error")
    assert error["msg"] == "event outbox delivery dead"
    assert error["err"]["message"] == "still down"
    assert (error["outboxId"], error["status"]) == (outbox_id, "dead")

  @pytest.mark.asyncio
  async def test_lets_one_failure_hold_back_no_other_delivery_of_the_batch(self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle) -> None:
    def fail_two(ev: ConsumerEvent) -> None:
      if ev.payload["n"] == 2:  # type: ignore[index]
        raise RuntimeError("boom")

    handle.effect = fail_two
    ids = [await enqueue(session, {"webhooks": "deferred"}, payload={"n": n}) for n in (1, 2, 3)]

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert len(handle.calls) == 3
    assert rpc.calls[1] == ("complete_event_deliveries", {"outbox_ids": [ids[0], ids[2]], "consumer_ids": ["webhooks", "webhooks"], "attempts": [1, 1]})
    assert rpc.calls[2][0] == "fail_event_delivery"
    assert (rpc.calls[2][1]["outbox_id"], rpc.calls[2][1]["error"]) == (ids[1], "boom")
    assert (summary.ran, summary.completed, summary.retried) == (3, 2, 1)

  @pytest.mark.asyncio
  async def test_never_runs_a_deferred_delivery_of_a_consumer_it_has_no_async_handler_for(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle
  ) -> None:
    await enqueue(session, {"attest-notify": "deferred"})

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert handle.calls == []
    assert rpc.names() == ["claim_event_deliveries", "fail_event_delivery"]
    assert rpc.calls[1][1]["consumer_id"] == "attest-notify"
    assert rpc.calls[1][1]["error"] == "no async consumer 'attest-notify' in this deployment"
    assert (summary.ran, summary.completed, summary.retried) == (0, 0, 1)

  @pytest.mark.asyncio
  async def test_fails_a_deferred_delivery_of_an_event_type_its_consumer_does_not_handle(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle
  ) -> None:
    await enqueue(session, {"webhooks": "deferred"}, event_type="transaction.synced")
    await dispatch_event_outbox(session, now=lambda: NOW_MS)
    assert handle.calls == []
    assert rpc.calls[1][1]["error"] == "consumer 'webhooks' does not handle transaction.synced"

  @pytest.mark.asyncio
  async def test_fails_a_consumer_run_that_outlasts_handler_timeout_ms(
    self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(outbox_dispatcher, "HANDLER_TIMEOUT_MS", 50)
    handle.effect = lambda _: asyncio.sleep(5)
    await enqueue(session, {"webhooks": "deferred"})

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert rpc.calls[1][1]["error"] == "timed out after 50 ms"
    assert summary.retried == 1
    assert HANDLER_TIMEOUT_MS < DISPATCH_LEASE_SECONDS * 1000

  @pytest.mark.asyncio
  async def test_counts_a_failure_whose_claim_was_lost_neither_retried_nor_dead(
    self, session: AsyncSession, shadow: None, handle: Handle, log: LogCapture, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    handle.effect = lambda _: (_ for _ in ()).throw(RuntimeError("slow"))
    fail = repository.fail_event_delivery

    async def after_a_newer_claim(s: AsyncSession, **kwargs: Any) -> str:
      # A newer claim took the delivery while this run was slow.
      await s.execute(text("UPDATE event_deliveries SET attempts = attempts + 1"))
      return await fail(s, **kwargs)

    monkeypatch.setattr(repository, "fail_event_delivery", after_a_newer_claim)
    outbox_id = await enqueue(session, {"webhooks": "deferred"})

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert (summary.ran, summary.completed, summary.retried, summary.dead) == (1, 0, 0, 0)
    [warned] = log.at("warn")
    assert warned["msg"] == "event outbox delivery failed after its claim was lost; the newer claim owns it"
    assert (warned["outboxId"], warned["status"]) == (outbox_id, "lease_lost")

  @pytest.mark.asyncio
  async def test_raises_when_a_failure_cannot_be_recorded(self, session: AsyncSession, shadow: None, rpc: Calls, handle: Handle) -> None:
    handle.effect = lambda _: (_ for _ in ()).throw(RuntimeError("boom"))
    rpc.fail["fail_event_delivery"] = PgError("XX000", "fail broke")
    await enqueue(session, {"webhooks": "deferred"})
    with pytest.raises(OutboxError) as raised:
      await dispatch_event_outbox(session, now=lambda: NOW_MS)
    assert raised.value.code == "XX000"


class TestADeliveryWhoseLeaseRanOutOnItsLastAttempt:
  """The claim takes it dead in SQL and answers claimed rows only."""

  async def claimed_at_cap(self, session: AsyncSession, consumers: dict[str, str | None]) -> int:
    outbox_id = await enqueue(session, consumers, attempts=DISPATCH_MAX_ATTEMPTS)
    await session.execute(
      text("UPDATE event_deliveries SET status = 'claimed', lease_until = now() - interval '1 second' WHERE outbox_id = :id"), {"id": outbox_id}
    )
    return outbox_id

  @pytest.mark.asyncio
  async def test_is_logged_as_an_error_once_the_claim_took_it_dead_and_counted(self, session: AsyncSession, shadow: None, log: LogCapture) -> None:
    dead = await self.claimed_at_cap(session, {"webhooks": "ok"})
    # Another dispatcher still runs this one: its lease has not run out.
    running = await enqueue(session, {"webhooks": "ok"}, attempts=DISPATCH_MAX_ATTEMPTS)
    await session.execute(
      text("UPDATE event_deliveries SET status = 'claimed', lease_until = now() + interval '1 minute' WHERE outbox_id = :id"), {"id": running}
    )
    # A delivery of another event that died earlier, with the same text: not this cycle's.
    earlier = await enqueue(session, {"attest-notify": "ok"}, attempts=DISPATCH_MAX_ATTEMPTS)
    await session.execute(
      text("UPDATE event_deliveries SET status = 'dead', last_error = 'lease expired on the last attempt' WHERE outbox_id = :id"), {"id": earlier}
    )

    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)

    assert summary.dead_on_lease_expiry == 1
    [error] = log.at("error")
    assert error["msg"] == "event outbox delivery dead"
    assert error["err"]["message"] == "lease expired on the last attempt"
    assert {k: error[k] for k in ("outboxId", "consumerId", "attempt", "status", "error")} == {
      "outboxId": dead,
      "consumerId": "webhooks",
      "attempt": 8,
      "status": "dead",
      "error": "lease expired on the last attempt",
    }
    assert (await statuses(session, dead))["webhooks"] == ("dead", 8, "lease expired on the last attempt")

  @pytest.mark.asyncio
  async def test_reads_nothing_more_when_no_delivery_is_on_its_last_attempt(
    self, session: AsyncSession, shadow: None, log: LogCapture, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads: list[Any] = []

    async def no_read(*args: Any) -> list[Any]:
      reads.append(args)
      return []

    monkeypatch.setattr(repository, "dead_deliveries_with_error", no_read)
    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)
    assert summary.dead_on_lease_expiry == 0
    assert reads == []
    assert log.at("error") == []

  @pytest.mark.asyncio
  async def test_is_still_logged_when_the_cycle_raises_after_the_claim(self, session: AsyncSession, shadow: None, rpc: Calls, log: LogCapture) -> None:
    dead = await self.claimed_at_cap(session, {"webhooks": "ok"})
    await enqueue(session, {"webhooks": "ok"})
    rpc.fail["complete_event_deliveries"] = PgError("XX000", "complete broke")

    with pytest.raises(OutboxError):
      await dispatch_event_outbox(session, now=lambda: NOW_MS)

    [error] = log.at("error")
    assert (error["msg"], error["outboxId"]) == ("event outbox delivery dead", dead)

  @pytest.mark.asyncio
  async def test_never_stops_the_dispatch_when_the_read_fails(
    self, session: AsyncSession, shadow: None, rpc: Calls, log: LogCapture, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
      raise PgError("XX000", "read broke")

    monkeypatch.setattr(repository, "deliveries_on_last_attempt", broken)
    await enqueue(session, {"webhooks": "ok"})
    summary = await dispatch_event_outbox(session, now=lambda: NOW_MS)
    assert (summary.claimed, summary.completed, summary.dead_on_lease_expiry) == (1, 1, 0)
    assert len(rpc.calls) == 2
    assert [(r["msg"], r["code"]) for r in log.at("warn")] == [("event outbox last-attempt read failed", "XX000")]


class TestRetryAfterSeconds:
  def test_doubles_from_30_seconds_per_attempt_and_stops_at_an_hour(self) -> None:
    assert [retry_after_seconds(a) for a in range(1, 9)] == [30, 60, 120, 240, 480, 960, 1920, 3600]
    assert retry_after_seconds(50) == 3600
    assert retry_after_seconds(0) == 30


class TestIsOutboxNotDeployed:
  def test_recognises_a_missing_function_or_table_only(self) -> None:
    for code in ["PGRST202", "PGRST205", "42883", "42P01"]:
      assert is_outbox_not_deployed(PgError(code, "x")) is True
    for code in ["42501", "XX000"]:
      assert is_outbox_not_deployed(PgError(code, "x")) is False
    assert is_outbox_not_deployed(RuntimeError("no code")) is False
    assert is_outbox_not_deployed(None) is False


# ── The writer and its kick (outbox.test.ts) ──────────────────────────────────────────────────────────────────────

COMPANY = "00000000-0000-4000-8000-000000000001"
REGISTERED = event(SupplierInvoiceRegistered(supplier_invoice={"id": "si-1"}, user_id="u1", company_id=COMPANY))


class Kicks:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.count = 0
    monkeypatch.setattr(outbox, "kick_event_outbox_dispatch", self)

  def __call__(self) -> None:
    self.count += 1


@pytest.fixture
def kicks(monkeypatch: pytest.MonkeyPatch) -> Kicks:
  return Kicks(monkeypatch)


@pytest.fixture(autouse=True)
def _reset_outbox_kick() -> Any:
  outbox.reset_outbox_kick_for_tests()
  yield
  outbox.reset_outbox_kick_for_tests()


class TestWriteShadowDeliveries:
  @pytest.mark.asyncio
  async def test_writes_the_event_and_its_deliveries_in_one_enqueue_bounded_by_a_timeout(
    self, session: AsyncSession, kicks: Kicks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seen: list[dict[str, Any]] = []
    enqueue_event = repository.enqueue_event

    async def spy(s: AsyncSession, **kwargs: Any) -> Any:
      timeout = (await s.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
      seen.append({**kwargs, "timeout": timeout})
      return await enqueue_event(s, **kwargs)

    monkeypatch.setattr(repository, "enqueue_event", spy)
    before = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()

    await outbox.write_shadow_deliveries(REGISTERED, [ShadowDelivery("attest-notify", "failed"), ShadowDelivery("webhooks", "ok")], session)

    assert seen == [
      {
        "event_type": "supplier_invoice.registered",
        "company_id": COMPANY,
        "payload": REGISTERED.payload.to_wire(),
        "consumer_ids": ["attest-notify", "webhooks"],
        "inline_results": {"attest-notify": "failed", "webhooks": "ok"},
        "timeout": "3s",
      }
    ]
    assert outbox.ENQUEUE_TIMEOUT_MS <= 5000
    # The bound is the enqueue's own: the emitter's transaction keeps its timeout.
    assert (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one() == before
    rows = (await session.execute(text("SELECT d.consumer_id, d.inline_result FROM event_deliveries d ORDER BY d.consumer_id"))).all()
    assert [tuple(r) for r in rows] == [("attest-notify", "failed"), ("webhooks", "ok")]
    # It wrote something: one dispatch cycle is scheduled.
    assert kicks.count == 1

  @pytest.mark.asyncio
  async def test_stores_no_company_for_a_company_id_that_is_not_a_uuid(self, session: AsyncSession, kicks: Kicks, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    async def spy(s: AsyncSession, **kwargs: Any) -> int:
      seen.append(kwargs["company_id"])
      return 1

    monkeypatch.setattr(repository, "enqueue_event", spy)
    other = event(SupplierInvoiceRegistered(supplier_invoice={"id": "si-1"}, user_id="u1", company_id="company-1"))
    await outbox.write_shadow_deliveries(other, [ShadowDelivery("webhooks", "ok")], session)
    assert seen == [None]

  @pytest.mark.asyncio
  async def test_schedules_no_dispatch_when_nothing_was_written(self, session: AsyncSession, kicks: Kicks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def deduped(s: AsyncSession, **kwargs: Any) -> None:
      return None

    monkeypatch.setattr(repository, "enqueue_event", deduped)
    await outbox.write_shadow_deliveries(REGISTERED, [ShadowDelivery("webhooks", "ok")], session)
    assert kicks.count == 0

  @pytest.mark.asyncio
  async def test_raises_on_a_failed_enqueue_an_outbox_not_deployed_included(self, session: AsyncSession, kicks: Kicks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(s: AsyncSession, **kwargs: Any) -> None:
      raise PgError("42883", "function enqueue_event does not exist")

    monkeypatch.setattr(repository, "enqueue_event", missing)
    with pytest.raises(OutboxError) as raised:
      await outbox.write_shadow_deliveries(REGISTERED, [ShadowDelivery("webhooks", "ok")], session)
    assert raised.value.code == "42883"
    assert kicks.count == 0

  @pytest.mark.asyncio
  async def test_makes_no_call_for_no_deliveries(self, session: AsyncSession, kicks: Kicks, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(repository, "enqueue_event", lambda *a, **k: calls.append(a))
    await outbox.write_shadow_deliveries(REGISTERED, [], session)
    assert calls == []


class TestKickEventOutboxDispatch:
  @pytest.mark.asyncio
  async def test_coalesces_a_burst_into_one_cycle_one_claim_round_trip_of_kick_batch_size(self) -> None:
    calls: list[dict[str, Any]] = []

    async def dispatch(**kwargs: Any) -> None:
      calls.append(kwargs)

    outbox.kick_event_outbox_dispatch(dispatch)
    outbox.kick_event_outbox_dispatch(dispatch)
    outbox.kick_event_outbox_dispatch(dispatch)
    assert calls == []
    await asyncio.sleep(0)
    assert calls == [{"batch_size": outbox.KICK_BATCH_SIZE, "max_batches": 1}]
    # Ran: the next emit gets a cycle of its own.
    outbox.kick_event_outbox_dispatch(dispatch)
    await asyncio.sleep(0)
    assert len(calls) == 2

  @pytest.mark.asyncio
  async def test_never_raises_a_failed_cycle_is_left_to_the_cron(self, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = capture_log(monkeypatch, outbox)

    async def dispatch(**kwargs: Any) -> None:
      raise RuntimeError("claim failed")

    outbox.kick_event_outbox_dispatch(dispatch)
    await asyncio.sleep(0)
    assert capture.messages("warn") == ["emit-triggered event outbox dispatch failed; the cron will retry"]

  @pytest.mark.asyncio
  async def test_runs_on_the_job_queue_inside_a_request_or_actor_coalesced_per_queue(self) -> None:
    # The TS's after(): in Fortknox the request's (or actor's) JobQueueManager, flushed after the work committed.
    from api.worker import JobQueueManager

    manager = JobQueueManager.set()
    try:
      outbox.kick_event_outbox_dispatch()
      outbox.kick_event_outbox_dispatch()
      assert [job[0] for job in manager._enqueued_jobs] == [outbox.KICK_ACTOR]
    finally:
      manager.reset()
      JobQueueManager.close()


class TestInstallEventOutbox:
  def test_installs_the_writer_on_the_event_bus(self) -> None:
    bus = EventBus()
    outbox.install_event_outbox(bus)
    assert bus._outbox_writer is outbox.write_shadow_deliveries


# ── The cron (src/app/api/events/dispatch/cron/__tests__/route.test.ts) ─────────────────────────────────────────────


class TestEventsDispatchCron:
  @pytest.mark.asyncio
  @pytest.mark.parametrize("mode", [None, "off"])
  async def test_returns_at_once_with_the_mode_off_no_session_no_dispatch(self, mode: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EVENT_OUTBOX_MODE", mode, raising=False)
    opened: list[Any] = []
    monkeypatch.setattr(jobs, "AsyncSessionMaker", lambda: opened.append(1))
    monkeypatch.setattr(outbox_dispatcher, "dispatch_event_outbox", lambda *a, **k: opened.append(2))
    assert await jobs._event_outbox_dispatch() == {"data": {"mode": "off", "skipped": True}}
    assert opened == []

  @pytest.mark.asyncio
  async def test_runs_one_dispatch_cycle_in_shadow_mode_and_answers_its_summary(self, shadow: None, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = outbox_dispatcher.OutboxDispatchSummary(mode="shadow", batches=2, claimed=230, completed=229, ran=12, retried=1, dead=0, oldest_age_ms=41_000)
    calls: list[dict[str, Any]] = []

    class FakeSession:
      async def __aenter__(self) -> "FakeSession":
        return self

      async def __aexit__(self, *exc: Any) -> None:
        return None

      async def commit(self) -> None:
        return None

    async def dispatch(session: Any, **kwargs: Any) -> Any:
      calls.append(kwargs)
      return summary

    monkeypatch.setattr(jobs, "AsyncSessionMaker", FakeSession)
    monkeypatch.setattr(outbox_dispatcher, "dispatch_event_outbox", dispatch)
    assert await jobs._event_outbox_dispatch() == {"data": summary.to_dict()}
    assert calls == [{}]

  def test_declares_a_time_limit_above_the_dispatcher_cycle_budget(self) -> None:
    assert jobs.DISPATCH_TIME_LIMIT_MS > DISPATCH_BUDGET_MS
    from api.worker import broker

    options = broker.get_actor("events.dispatch").options
    assert (options["time_limit"], options["max_retries"]) == (jobs.DISPATCH_TIME_LIMIT_MS, 0)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "event_outbox_timeout") as url:
    yield url


class TestAConsumerCutOffMidQuery:
  """The timeout cancels the consumer while its statement runs on the dispatcher's session. Needs a database whose
  transactions really commit (api.tests.fixtures.scratch): a cancelled statement invalidates the connection's
  transaction, which inside the `session` fixture's outer transaction nothing but the fixture can roll back."""

  @pytest.mark.asyncio
  async def test_records_the_timeout_and_carries_on_with_the_batch(
    self, scratch_url: str, shadow: None, rpc: Calls, handle: Handle, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(outbox_dispatcher, "HANDLER_TIMEOUT_MS", 200)
    engine = create_async_engine(dsn=scratch_url, application_name="test_event_outbox_timeout", pool_size=2, pool_recycle=-1)
    try:
      async with AsyncSession(engine, expire_on_commit=False) as seed:
        slow = await enqueue(seed, {"webhooks": "deferred"}, payload={"n": 1})
        fine = await enqueue(seed, {"webhooks": "deferred"}, payload={"n": 2})
        await seed.commit()

      async with AsyncSession(engine, expire_on_commit=False) as dispatcher:

        async def query(ev: ConsumerEvent) -> None:
          if ev.payload["n"] == 1:  # type: ignore[index]
            await dispatcher.execute(text("SELECT pg_sleep(3)"))

        handle.effect = query
        summary = await dispatch_event_outbox(dispatcher, now=lambda: NOW_MS)

      assert len(handle.calls) == 2
      assert rpc.calls[1] == ("complete_event_deliveries", {"outbox_ids": [fine], "consumer_ids": ["webhooks"], "attempts": [1]})
      assert (rpc.calls[2][0], rpc.calls[2][1]["outbox_id"], rpc.calls[2][1]["error"]) == ("fail_event_delivery", slow, "timed out after 200 ms")
      assert (summary.ran, summary.completed, summary.retried, summary.dead) == (2, 1, 1, 0)
      async with AsyncSession(engine) as check:
        assert await statuses(check, slow) == {"webhooks": ("pending", 1, "timed out after 200 ms")}
        assert (await statuses(check, fine))["webhooks"][0] == "done"
    finally:
      await engine.dispose()
