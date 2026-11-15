"""Ports of src/lib/webhooks/__tests__/dispatcher-auto-disable.test.ts, dispatcher-stuck-recovery.test.ts,
verification-gates.test.ts and src/app/api/webhooks/dispatch/cron/__tests__/route.test.ts.

The TS recorded the dispatcher's PostgREST calls against a stub; here deliveries and webhooks are real rows. Where a
case was about the arguments handed to an RPC or the order of writes, the ported RPC function or the write helper is
wrapped to record its calls.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.events.bus import EventBus
from api.events.types import CustomerCreated, event
from api.tests.events.conftest import Tenant, capture_log, delivery_row, insert_delivery, insert_webhook
from api.webhooks import dispatch_kick, dispatcher, handler, jobs, repository, verification
from api.webhooks.dispatcher import (
  CYCLE_BUDGET_MS,
  DEFAULT_BATCH_SIZE,
  MAX_ATTEMPTS,
  REQUEST_TIMEOUT_MS,
  RETRY_BACKOFF_SECONDS,
  STUCK_RECOVERY_SLACK_MS,
  DispatchSummary,
  dispatch_due_deliveries,
)
from api.webhooks.pinned_fetch import PinnedFetchInit, PinnedOk
from api.webhooks.repository import RecoveredDelivery
from api.webhooks.verification import VerificationSweepSummary
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 7, 30, 10, 0, tzinfo=UTC)


def ok_result(status: int = 200, body: str = '{"ok":true}', headers: dict[str, str] | None = None) -> PinnedOk:
  return PinnedOk(
    status=status,
    headers=headers if headers is not None else {"content-type": "application/json"},
    body=body,
    body_truncated=False,
    pinned_address="93.184.216.34",
  )


class Receiver:
  def __init__(self, result: Any = None, on_post: Any = None) -> None:
    self.posted: list[str] = []
    self.inits: list[PinnedFetchInit] = []
    self.result = result or ok_result()
    self.on_post = on_post

  async def __call__(self, url: str, init: PinnedFetchInit) -> Any:
    self.posted.append(init.headers["X-Gnubok-Delivery"])
    self.inits.append(init)
    if self.on_post:
      await self.on_post(init.headers["X-Gnubok-Delivery"])
    return self.result


async def seed(session: AsyncSession, tenant: Tenant, count: int = 1, attempts: int = 0, **webhook: Any) -> tuple[UUID, list[UUID]]:
  webhook_id = await insert_webhook(session, tenant.company_id, **webhook)
  deliveries = [
    await insert_delivery(
      session,
      tenant.company_id,
      webhook_id,
      status="pending" if attempts == 0 else "failed",
      attempts=attempts,
      next_attempt_at=NOW - timedelta(minutes=10 - i),
    )
    for i in range(count)
  ]
  return webhook_id, deliveries


class RecoverSpy:
  def __init__(self, result: list[RecoveredDelivery] | None = None) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result = result

  async def __call__(self, session: AsyncSession, **kwargs: Any) -> list[RecoveredDelivery]:
    self.calls.append(kwargs)
    if self.result is not None:
      return self.result
    return await _real_recover(session, **kwargs)


_real_recover = repository.recover_stuck_webhook_deliveries


# ── auto-disable ─────────────────────────────────────────────────────────────────────────────────────────────────


async def security_events(session: AsyncSession, webhook_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT * FROM audit_log WHERE action = 'SECURITY_EVENT' AND record_id = :id"), {"id": webhook_id})).all()


GONE = ok_result(410, "{}")


class TestAutoDisable:
  @pytest.mark.asyncio
  async def test_writes_a_company_scoped_security_event_attributed_to_the_system_dispatcher(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id, [delivery_id] = await seed(session, tenant)
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(GONE))
    assert summary.dead == 1
    hook = (await session.execute(text("SELECT active, disabled_reason, disabled_at FROM webhooks WHERE id = :id"), {"id": webhook_id})).one()
    assert (hook.active, hook.disabled_reason) == (False, "http_410_gone") and hook.disabled_at is not None
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.error, row.response_status, row.delivered_at) == ("dead", "http_410_gone", 410, None)

    [audit] = await security_events(session, webhook_id)
    assert (audit.company_id, audit.table_name, audit.user_id, audit.actor_id, audit.actor_type, audit.actor_label) == (
      tenant.company_id,
      "webhooks",
      None,
      None,
      "system",
      "webhook-dispatcher",
    )
    assert "http_410_gone" in audit.description and '(was "Bokföring")' in audit.description
    assert audit.old_state["active"] is True
    assert audit.new_state["active"] is False and audit.new_state["disabled_reason"] == "http_410_gone"

  @pytest.mark.asyncio
  async def test_records_an_already_set_disabled_at_as_postgrest_returned_it(self, session: AsyncSession, tenant: Tenant) -> None:
    # A delivery queued before a manual disable still runs (the claim does not filter on active/disabled_at). The TS
    # copied p.disabled_at, the PostgREST timestamptz string: microseconds without trailing zeros and '+00:00', not
    # toISOString's milliseconds and 'Z'.
    webhook_id, _ = await seed(session, tenant)
    await session.execute(
      text("UPDATE webhooks SET active = false, disabled_reason = 'manual', disabled_at = '2026-11-15T22:20:32.819420+00' WHERE id = :id"),
      {"id": webhook_id},
    )
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(GONE))
    [audit] = await security_events(session, webhook_id)
    assert audit.old_state == {"active": False, "disabled_at": "2026-11-15T22:20:32.81942+00:00", "disabled_reason": "manual"}

  def test_never_selects_a_user_id_column_from_webhooks(self) -> None:
    import inspect

    source = inspect.getsource(dispatcher)
    for select in [line for line in source.splitlines() if "SELECT" in line and "FROM webhooks" in line]:
      assert "user_id" not in select

  @pytest.mark.asyncio
  async def test_keeps_the_audit_row_company_scoped_when_the_prior_state_snapshot_read_fails(
    self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    webhook_id, _ = await seed(session, tenant)
    original = session.execute

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      if "SELECT company_id, name, active" in str(statement):
        await original(text("SELECT x FROM webhooks"))  # 42703, inside the snapshot's savepoint
      return await original(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(GONE))
    monkeypatch.undo()
    [audit] = await security_events(session, webhook_id)
    assert (audit.company_id, audit.actor_type, audit.old_state) == (tenant.company_id, "system", None)
    assert "prior snapshot unavailable" in audit.description

  @pytest.mark.asyncio
  async def test_surfaces_a_failed_audit_insert_at_error_level(self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> None:
    webhook_id, _ = await seed(session, tenant)
    logs = capture_log(monkeypatch, dispatcher)
    original = session.execute

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      if "INSERT INTO audit_log" in str(statement):
        await original(text("SELECT 1/0"))
      return await original(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(GONE))
    monkeypatch.undo()
    [record] = [r for r in logs.at("error") if r["msg"] == "audit_log insert failed for webhook auto-disable"]
    assert (record["webhookId"], record["companyId"], record["reason"]) == (str(webhook_id), str(tenant.company_id), "http_410_gone")
    assert "err" in record
    # Never degraded to warn.
    assert "audit_log insert failed for webhook auto-disable" not in logs.messages("warn")


# ── stuck in_flight recovery, per-row re-stamp, cycle budget ─────────────────────────────────────────────────────


class TestStuckRecoveryWindow:
  @pytest.mark.asyncio
  async def test_derives_a_window_wider_than_one_bounded_cycle(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    spy = RecoverSpy()
    monkeypatch.setattr(repository, "recover_stuck_webhook_deliveries", spy)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver())
    window_ms = (NOW - spy.calls[0]["stuck_before"]) / timedelta(milliseconds=1)
    assert window_ms == 160_000
    assert window_ms == CYCLE_BUDGET_MS + REQUEST_TIMEOUT_MS + STUCK_RECOVERY_SLACK_MS
    assert window_ms > REQUEST_TIMEOUT_MS * 2
    assert window_ms > CYCLE_BUDGET_MS
    assert spy.calls[0]["now"] == NOW

  @pytest.mark.asyncio
  async def test_uses_the_same_window_for_the_5_row_kick_as_for_the_50_row_cron(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    windows = []
    for batch_size in (5, DEFAULT_BATCH_SIZE, 500):
      spy = RecoverSpy()
      monkeypatch.setattr(repository, "recover_stuck_webhook_deliveries", spy)
      await dispatch_due_deliveries(session, batch_size=batch_size, now=NOW, pinned_fetch_impl=Receiver())
      windows.append((NOW - spy.calls[0]["stuck_before"]) / timedelta(milliseconds=1))
    assert windows == [160_000, 160_000, 160_000]

  @pytest.mark.asyncio
  async def test_hands_the_attempts_cap_and_the_retry_schedule_to_the_sweep(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    spy = RecoverSpy()
    monkeypatch.setattr(repository, "recover_stuck_webhook_deliveries", spy)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver())
    assert spy.calls[0]["max_attempts"] == MAX_ATTEMPTS == 8
    assert spy.calls[0]["backoff"] == list(RETRY_BACKOFF_SECONDS) == [60, 300, 1800, 7200, 43200, 86400, 172800]

  @pytest.mark.asyncio
  async def test_surfaces_the_sweep_outcome_in_the_summary_dead_rows_separately(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from uuid import uuid4

    spy = RecoverSpy([RecoveredDelivery(uuid4(), "failed", 2), RecoveredDelivery(uuid4(), "dead", 8), RecoveredDelivery(uuid4(), "dead", 8)])
    monkeypatch.setattr(repository, "recover_stuck_webhook_deliveries", spy)
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver())
    assert (summary.recovered, summary.recovered_dead) == (3, 2)


class WriteLog:
  """Records the dispatcher's touch and terminal writes, in order."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.writes: list[tuple[str, UUID]] = []
    touch, delivered = dispatcher._touch_in_flight, dispatcher._mark_delivered

    async def _touch(session: AsyncSession, delivery_id: UUID) -> bool:
      self.writes.append(("touch", delivery_id))
      return await touch(session, delivery_id)

    async def _delivered(session: AsyncSession, delivery_id: UUID, outcome: Any) -> None:
      self.writes.append(("delivered", delivery_id))
      await delivered(session, delivery_id, outcome)

    monkeypatch.setattr(dispatcher, "_touch_in_flight", _touch)
    monkeypatch.setattr(dispatcher, "_mark_delivered", _delivered)


class TestPerRowRestamp:
  @pytest.mark.asyncio
  async def test_re_stamps_each_row_immediately_before_its_own_attempt(self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> None:
    _, ids = await seed(session, tenant, count=3)
    log = WriteLog(monkeypatch)
    receiver = Receiver()
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert summary.delivered == 3
    assert receiver.posted == [str(i) for i in ids]
    # touch, terminal, touch, terminal, touch, terminal.
    assert log.writes == [w for i in ids for w in (("touch", i), ("delivered", i))]

  @pytest.mark.asyncio
  async def test_touch_re_stamps_updated_at_and_matches_only_in_flight_rows(self, session: AsyncSession, tenant: Tenant) -> None:
    from api.tests.events.conftest import set_updated_at

    _, [delivery_id] = await seed(session, tenant)
    await session.execute(text("UPDATE webhook_deliveries SET status = 'in_flight' WHERE id = :id"), {"id": delivery_id})
    await set_updated_at(session, delivery_id, NOW - timedelta(hours=1))
    assert await dispatcher._touch_in_flight(session, delivery_id) is True
    assert (await delivery_row(session, delivery_id)).updated_at > NOW
    await session.execute(text("UPDATE webhook_deliveries SET status = 'failed' WHERE id = :id"), {"id": delivery_id})
    assert await dispatcher._touch_in_flight(session, delivery_id) is False

  @pytest.mark.asyncio
  async def test_drops_the_post_when_the_touch_shows_the_row_is_no_longer_ours(self, session: AsyncSession, tenant: Tenant) -> None:
    _, ids = await seed(session, tenant, count=3)

    async def another_cycle_takes_row_2(posted: str) -> None:
      if posted == str(ids[0]):
        await session.execute(text("UPDATE webhook_deliveries SET status = 'failed' WHERE id = :id"), {"id": ids[1]})

    receiver = Receiver(on_post=another_cycle_takes_row_2)
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert receiver.posted == [str(ids[0]), str(ids[2])]
    assert (summary.skipped, summary.delivered) == (1, 2)
    # No terminal write for the row no longer ours.
    row = await delivery_row(session, ids[1])
    assert (row.status, row.attempts) == ("failed", 0)

  @pytest.mark.asyncio
  async def test_reconciles_the_summary(self, session: AsyncSession, tenant: Tenant) -> None:
    _, ids = await seed(session, tenant, count=3)

    async def lose_row_3(posted: str) -> None:
      await session.execute(text("UPDATE webhook_deliveries SET status = 'pending' WHERE id = :id"), {"id": ids[2]})

    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(on_post=lose_row_3))
    assert summary.picked == 3
    assert summary.delivered + summary.failed + summary.dead + summary.skipped + summary.released == summary.picked


class FakeClock:
  def __init__(self) -> None:
    self.ms = 1_000_000.0

  def __call__(self) -> float:
    return self.ms


class TestCycleBudget:
  @pytest.mark.asyncio
  async def test_hands_back_unattempted_claims_instead_of_stranding_them(self, session: AsyncSession, tenant: Tenant) -> None:
    _, ids = await seed(session, tenant, count=3)
    clock = FakeClock()

    async def eat_the_budget(posted: str) -> None:
      clock.ms += CYCLE_BUDGET_MS

    receiver = Receiver(on_post=eat_the_budget)
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver, monotonic_ms=clock)
    assert receiver.posted == [str(ids[0])]
    assert (summary.delivered, summary.released, summary.picked) == (1, 2, 3)
    for released in ids[1:]:
      row = await delivery_row(session, released)
      # Back to 'pending' (never attempted), re-claimable at once, attempts and error untouched.
      assert (row.status, row.next_attempt_at, row.attempts, row.error) == ("pending", NOW, 0, None)

  @pytest.mark.asyncio
  async def test_releases_a_previously_attempted_row_back_to_failed(self, session: AsyncSession, tenant: Tenant) -> None:
    _, ids = await seed(session, tenant, count=3, attempts=2)
    await session.execute(text("UPDATE webhook_deliveries SET error = 'HTTP 500' WHERE id = ANY(:ids)"), {"ids": ids})
    clock = FakeClock()

    async def eat_the_budget(posted: str) -> None:
      clock.ms += CYCLE_BUDGET_MS

    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(on_post=eat_the_budget), monotonic_ms=clock)
    assert summary.released == 2
    row = await delivery_row(session, ids[2])
    assert (row.status, row.next_attempt_at, row.attempts, row.error) == ("failed", NOW, 2, "HTTP 500")


# ── outcomes ─────────────────────────────────────────────────────────────────────────────────────────────────────


class TestOutcomes:
  @pytest.mark.asyncio
  async def test_delivers_a_signed_envelope_and_keeps_only_safe_response_headers(self, session: AsyncSession, tenant: Tenant) -> None:
    _, [delivery_id] = await seed(session, tenant)
    result = ok_result(headers={"content-type": "application/json", "server": "nginx/1.21.6", "set-cookie": "s=1", "x-request-id": "r1"})
    receiver = Receiver(result)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    [init] = receiver.inits
    created = int(NOW.timestamp())
    assert init.body == (
      f'{{"id":"{delivery_id}","type":"invoice.paid","api_version":"2026-05-12","created":{created},"data":{{"object":{{"id":"inv-1"}}}},"previous_attributes":null}}'
    )
    assert init.headers["X-Gnubok-Signature"].startswith(f"t={created},v1=")
    assert (init.headers["X-Request-Id"], init.headers["User-Agent"], init.timeout_ms, init.max_response_bytes) == (
      f"whdel_{delivery_id}",
      "gnubok-webhook/1",
      10_000,
      4096,
    )
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts, row.response_status, row.response_body) == ("delivered", 1, 200, '{"ok":true}')
    assert row.response_headers == {"content-type": "application/json", "x-request-id": "r1"}
    assert row.delivered_at is not None

  @pytest.mark.asyncio
  async def test_a_5xx_is_retried_on_the_backoff_and_html_bodies_are_not_kept(self, session: AsyncSession, tenant: Tenant) -> None:
    _, [delivery_id] = await seed(session, tenant)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(ok_result(503, "<html>", {"content-type": "text/html"})))
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts, row.error, row.response_body, row.next_attempt_at) == ("failed", 1, "HTTP 503", None, NOW + timedelta(seconds=60))

  @pytest.mark.asyncio
  async def test_the_last_attempt_goes_dead_with_attempts_exhausted(self, session: AsyncSession, tenant: Tenant) -> None:
    _, [delivery_id] = await seed(session, tenant, attempts=MAX_ATTEMPTS - 1)
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(ok_result(500)))
    row = await delivery_row(session, delivery_id)
    assert (summary.dead, row.status, row.attempts, row.error) == (1, "dead", MAX_ATTEMPTS, "attempts_exhausted")

  @pytest.mark.asyncio
  async def test_a_cross_tenant_row_is_refused(self, session: AsyncSession, tenant: Tenant) -> None:
    from api.tests.fixtures.pg import insert_company

    other_company = await insert_company(session, tenant.user_id)
    _, [delivery_id] = await seed(session, tenant)
    # A poisoned row: the INSERT trigger forbids it, so it is forged past the trigger.
    await session.execute(text("ALTER TABLE webhook_deliveries DISABLE TRIGGER USER"))
    await session.execute(text("UPDATE webhook_deliveries SET company_id = :c WHERE id = :id"), {"c": other_company, "id": delivery_id})
    await session.execute(text("ALTER TABLE webhook_deliveries ENABLE TRIGGER USER"))
    receiver = Receiver()
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert receiver.posted == [] and summary.dead == 1
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.error, row.attempts) == ("dead", "cross_tenant_mismatch", 0)

  @pytest.mark.asyncio
  async def test_a_webhook_deleted_after_the_claim_marks_the_delivery_dead(
    self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, [delivery_id] = await seed(session, tenant)

    async def no_webhooks(session: AsyncSession, ids: list[UUID]) -> dict[UUID, Any]:
      return {}

    monkeypatch.setattr(dispatcher, "_load_webhooks_by_ids", no_webhooks)
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver())
    row = await delivery_row(session, delivery_id)
    assert (summary.dead, row.status, row.error) == (1, "dead", "webhook_deleted")

  @pytest.mark.asyncio
  async def test_a_redirect_or_unsafe_url_goes_dead_and_disables_the_webhook(self, session: AsyncSession, tenant: Tenant) -> None:
    from api.webhooks.pinned_fetch import PinnedRedirectBlocked, PinnedUnsafeUrl

    webhook_id, [delivery_id] = await seed(session, tenant)
    await dispatch_due_deliveries(
      session,
      now=NOW,
      pinned_fetch_impl=Receiver(PinnedRedirectBlocked(status=302, detail="Receiver returned 302; redirects are refused.", pinned_address="1.1.1.1")),
    )
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.error, row.response_status) == ("dead", "redirect_blocked", 302)

    tenant2_hook, [d2] = await seed(session, tenant)
    await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=Receiver(PinnedUnsafeUrl(reason="private_address", detail="10.0.0.1")))
    assert (await delivery_row(session, d2)).error == "url_unsafe:private_address"
    disabled = (
      await session.execute(text("SELECT count(*) FROM webhooks WHERE id IN (:a, :b) AND active = false"), {"a": webhook_id, "b": tenant2_hook})
    ).scalar()
    assert disabled == 2


# ── verification gates ───────────────────────────────────────────────────────────────────────────────────────────


class TestFanOutGate:
  @pytest.mark.asyncio
  async def test_enqueues_only_for_verified_endpoints_and_legacy_ones_inside_their_grace_window(
    self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    future, past = datetime.now(UTC) + timedelta(days=10), datetime.now(UTC) - timedelta(days=1)
    hooks = {
      "verified": await insert_webhook(session, tenant.company_id, event_type="customer.created", verified=True),
      "grace": await insert_webhook(session, tenant.company_id, event_type="customer.created", verified=False, grace_ends_at=future),
      "pending": await insert_webhook(session, tenant.company_id, event_type="customer.created", verified=False),
      "paused": await insert_webhook(session, tenant.company_id, event_type="customer.created", verified=False, grace_ends_at=past),
    }
    kicks: list[None] = []
    monkeypatch.setattr(dispatch_kick, "kick_webhook_dispatch", lambda: kicks.append(None))
    bus = EventBus()
    monkeypatch.setattr(handler, "_registered", [])
    handler.register_webhook_handler(bus)
    await bus.emit(event(CustomerCreated(customer={"id": "c1"}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)

    rows = (
      await session.execute(
        text("SELECT webhook_id, payload, request_id, api_version, status FROM webhook_deliveries WHERE company_id = :c"), {"c": tenant.company_id}
      )
    ).all()
    assert sorted(r.webhook_id for r in rows) == sorted([hooks["verified"], hooks["grace"]])
    # userId is minimised away; one fan-out correlation id for the batch.
    assert rows[0].payload == {"customer": {"id": "c1"}, "companyId": str(tenant.company_id)}
    assert len({r.request_id for r in rows}) == 1 and rows[0].request_id.startswith("whfan_")
    assert {(r.api_version, r.status) for r in rows} == {("2026-05-12", "pending")}
    assert len(kicks) == 1


class TestDispatchGate:
  @pytest.mark.asyncio
  async def test_withholds_a_delivery_to_a_pending_endpoint(self, session: AsyncSession, tenant: Tenant) -> None:
    _, [delivery_id] = await seed(session, tenant, verified=False)
    receiver = Receiver()
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert receiver.posted == []
    assert (summary.picked, summary.withheld, summary.delivered, summary.dead) == (1, 1, 0, 0)
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.attempts) == ("failed", 1) and row.error.startswith("endpoint_unverified")

  @pytest.mark.asyncio
  async def test_takes_a_withheld_delivery_terminal_when_attempts_run_out(self, session: AsyncSession, tenant: Tenant) -> None:
    _, [delivery_id] = await seed(session, tenant, attempts=MAX_ATTEMPTS - 1, verified=False, grace_ends_at=NOW - timedelta(days=1))
    receiver = Receiver()
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert receiver.posted == [] and (summary.withheld, summary.dead) == (1, 1)
    row = await delivery_row(session, delivery_id)
    assert (row.status, row.error) == ("dead", "endpoint_unverified")

  @pytest.mark.asyncio
  async def test_keeps_delivering_to_a_legacy_endpoint_inside_its_grace_window(self, session: AsyncSession, tenant: Tenant) -> None:
    await seed(session, tenant, verified=False, grace_ends_at=NOW + timedelta(days=10))
    receiver = Receiver()
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert len(receiver.posted) == 1 and (summary.delivered, summary.withheld) == (1, 0)

  @pytest.mark.asyncio
  async def test_pauses_a_legacy_endpoint_after_its_grace_window_closes(self, session: AsyncSession, tenant: Tenant) -> None:
    await seed(session, tenant, verified=False, grace_ends_at=NOW - timedelta(days=1))
    receiver = Receiver()
    summary = await dispatch_due_deliveries(session, now=NOW, pinned_fetch_impl=receiver)
    assert receiver.posted == [] and (summary.withheld, summary.delivered) == (1, 0)


# ── dispatch cron ────────────────────────────────────────────────────────────────────────────────────────────────


class TestDispatchCron:
  @pytest.fixture
  def cron(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {"order": []}

    class SessionCtx:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *exc: Any) -> None:
        return None

    async def verify(s: AsyncSession) -> VerificationSweepSummary:
      calls["order"].append("verify")
      return calls.get("verification", VerificationSweepSummary())

    async def dispatch(s: AsyncSession, **kw: Any) -> DispatchSummary:
      calls["order"].append("dispatch")
      calls["dispatch_kwargs"] = kw
      if "error" in calls:
        raise calls["error"]
      return calls.get("summary", DispatchSummary())

    monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionCtx)
    monkeypatch.setattr(verification, "run_due_verifications", verify)
    monkeypatch.setattr(dispatcher, "dispatch_due_deliveries", dispatch)
    return calls

  @pytest.mark.asyncio
  async def test_returns_the_dispatch_summary_and_the_verification_sweep(self, cron: dict[str, Any]) -> None:
    cron["summary"] = DispatchSummary(picked=3, delivered=2, failed=1, recovered=1, recovered_dead=1)
    cron["verification"] = VerificationSweepSummary(picked=1, verified=1)
    result = await jobs._webhook_dispatch()
    assert result == {
      "data": {
        "picked": 3,
        "delivered": 2,
        "failed": 1,
        "dead": 0,
        "skipped": 0,
        "released": 0,
        "withheld": 0,
        "recovered": 1,
        "recoveredDead": 1,
        "verification": {"picked": 1, "verified": 1, "failed": 0, "skipped": 0},
      }
    }

  @pytest.mark.asyncio
  async def test_runs_due_verifications_before_the_dispatch_cycle_with_the_default_batch(self, cron: dict[str, Any]) -> None:
    await jobs._webhook_dispatch()
    assert cron["order"] == ["verify", "dispatch"]
    assert cron["dispatch_kwargs"] == {}

  @pytest.mark.asyncio
  async def test_a_failed_cycle_fails_the_run(self, cron: dict[str, Any]) -> None:
    cron["error"] = RuntimeError("db down")
    with pytest.raises(RuntimeError, match="db down"):
      await jobs._webhook_dispatch()

  def test_the_actor_time_limit_stays_above_the_cycle_budget(self) -> None:
    assert jobs.DISPATCH_TIME_LIMIT_MS == 300_000 > CYCLE_BUDGET_MS
    assert jobs.webhook_dispatch is not None
