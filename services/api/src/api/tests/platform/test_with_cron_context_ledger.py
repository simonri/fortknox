"""Port of src/lib/api/__tests__/with-cron-context-ledger.test.ts: with_cron_context records each run in the cron_runs
ledger (lib/cron/run-ledger.ts, events.api.03): a row when it starts, closed as ok or failed when the body returns or
raises, and the error tracker drained before the run ends.

The ledger is events' and with_cron_context keeps it with lib/api/with-cron-context.ts at the pin (platform.delta.03):
every case waits for it (needs_stub). What the cases expect of the pin's with_cron_context: it calls
`start_cron_run`, `finish_cron_run(run, outcome, None, wait_ms)` and `flush_observability(wait_ms)` as module names of
api.common.cron_context, and reads the job's limit from `scheduled_job_for(operation)` (lib/cron/schedule.ts, events'),
an actor's time limit where Accounted read the route's maxDuration.

A Fortknox cron is a Dramatiq actor (PLAN 4.5): it has no request, so a route path becomes the operation and an answer
becomes what the body returns. No counterpart: an answer of 400 or above counted as failed (an actor's failure is a
raise, which the failed-run case covers) and the caller without the cron secret (an actor has no caller to refuse).
"""

from dataclasses import dataclass, field
from typing import Any

import pytest
from api.common import cron_context
from api.common.cron_context import CronContext, with_cron_context
from structlog.testing import capture_logs

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.events.run_ledger.start_cron_run")]


@dataclass
class Ledger:
  order: list[str] = field(default_factory=list)
  starts: list[dict[str, Any]] = field(default_factory=list)
  finishes: list[tuple[Any, dict[str, Any], Any, int]] = field(default_factory=list)
  flushes: list[int] = field(default_factory=list)
  run: Any = "run-1"
  limits: dict[str, int] = field(default_factory=lambda: {"cron.payment_order_status": 300, "cron.event_outbox_dispatch": 60})
  clock: list[float] = field(default_factory=lambda: [1_000_000.0])


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
  led = Ledger()

  async def start_cron_run(entry: dict[str, Any]) -> Any:
    led.order.append("start")
    led.starts.append(entry)
    return led.run

  async def finish_cron_run(run: Any, outcome: dict[str, Any], session: Any, wait_ms: int) -> None:
    led.order.append("finish")
    led.finishes.append((run, outcome, session, wait_ms))

  async def flush_observability(wait_ms: int) -> bool:
    led.order.append("flush")
    led.flushes.append(wait_ms)
    return True

  def scheduled_job_for(operation: str) -> Any:
    seconds = led.limits.get(operation)
    return None if seconds is None else type("Scheduled", (), {"max_duration_seconds": seconds})()

  monkeypatch.setattr(cron_context, "start_cron_run", start_cron_run)
  monkeypatch.setattr(cron_context, "finish_cron_run", finish_cron_run)
  monkeypatch.setattr(cron_context, "flush_observability", flush_observability)
  monkeypatch.setattr(cron_context, "scheduled_job_for", scheduled_job_for)
  monkeypatch.setattr(cron_context.time, "time", lambda: led.clock[0])
  return led


async def ok(ctx: CronContext) -> Any:
  return {"ok": True}


class TestTheRunLedger:
  async def test_gives_the_close_and_the_flush_only_the_time_the_job_has_left(self, ledger: Ledger) -> None:
    # The dispatch job may run 60 s. The body returns 57.5 s into the run.
    async def late(ctx: CronContext) -> Any:
      ledger.clock[0] += 57.5
      return {"ok": True}

    await with_cron_context("cron.event_outbox_dispatch")(late)()
    # 60 s less the 2 s kept for the end leaves 0.5 s: the close still gets its floor of a second (an unclosed row
    # reads as a killed run), the flush only what is left.
    assert ledger.finishes[0][3] == 1_000
    assert ledger.flushes == [500]

  async def test_gives_a_quick_run_the_full_close_wait_and_the_full_flush(self, ledger: Ledger) -> None:
    await with_cron_context("cron.payment_order_status")(ok)()
    assert ledger.finishes[0][3] == 4_000
    assert ledger.flushes == [2_000]

  async def test_opens_the_run_before_the_body_with_the_operation_and_its_limit_and_closes_it_as_ok_with_what_it_returned(self, ledger: Ledger) -> None:
    async def body(ctx: CronContext) -> Any:
      ledger.order.append("handler")
      return {"data": {"checked": 23, "deferred": 0}}

    result = await with_cron_context("cron.payment_order_status")(body)()
    assert ledger.order == ["start", "handler", "finish", "flush"]
    [start] = ledger.starts
    assert (start["operation"], start["limit_ms"], start["request_id"].startswith("cron_")) == ("cron.payment_order_status", 300_000, True)
    [(run, outcome, session, _)] = ledger.finishes
    assert (run, session) == ("run-1", None)
    assert (outcome["status"], outcome["summary"], isinstance(outcome["duration_ms"], int)) == ("ok", {"checked": 23, "deferred": 0}, True)
    # What the body returned is still the run's result.
    assert result == {"data": {"checked": 23, "deferred": 0}}

  async def test_records_a_job_the_schedule_does_not_limit_without_a_limit(self, ledger: Ledger) -> None:
    await with_cron_context("cron.connector_sync")(ok)()
    assert ledger.starts[0]["limit_ms"] is None
    assert (ledger.finishes[0][1]["status"], ledger.finishes[0][1]["summary"]) == ("ok", {"ok": True})

  async def test_closes_the_run_as_failed_when_the_body_raises_with_the_error_and_still_raises(self, ledger: Ledger) -> None:
    async def broken(ctx: CronContext) -> Any:
      raise TypeError("rows is not iterable")

    with pytest.raises(TypeError):
      await with_cron_context("cron.test")(broken)()
    [(_, outcome, _, _)] = ledger.finishes
    assert (outcome["status"], outcome["error"]) == ("failed", "TypeError: rows is not iterable")
    assert ledger.order == ["start", "finish", "flush"]

  async def test_reports_nothing_to_the_error_tracker_for_a_run_that_completed(self, ledger: Ledger) -> None:
    with capture_logs() as logs:
      await with_cron_context("cron.test")(ok)()
    assert [line for line in logs if line["log_level"] == "error"] == []

  async def test_records_a_skipped_extension_as_a_run_the_schedule_called_the_job_and_the_job_answered(
    self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.integrations.registry import extension_registry

    monkeypatch.setattr(extension_registry, "get", lambda extension_id: None)
    ran: list[CronContext] = []

    async def body(ctx: CronContext) -> Any:
      ran.append(ctx)

    await with_cron_context("cron.test", require_extension="shopify")(body)()  # type: ignore[call-arg]
    assert ran == []
    [(_, outcome, _, _)] = ledger.finishes
    assert (outcome["status"], outcome["summary"]) == ("ok", {"skipped": True, "reason": "extension_disabled"})

  async def test_runs_the_job_all_the_same_when_the_ledger_gave_no_row_and_keeps_no_summary_nobody_reads(self, ledger: Ledger) -> None:
    ledger.run = None
    assert await with_cron_context("cron.test")(ok)() == {"ok": True}
    [(run, outcome, _, _)] = ledger.finishes
    assert (run, outcome["status"], outcome["summary"]) == (None, "ok", None)

  async def test_keeps_no_summary_of_a_result_that_is_too_large(self, ledger: Ledger) -> None:
    async def large(ctx: CronContext) -> Any:
      return {"data": {"rows": "x" * 5_000}}

    await with_cron_context("cron.test")(large)()
    assert (ledger.finishes[-1][1]["status"], ledger.finishes[-1][1]["summary"]) == ("ok", None)
