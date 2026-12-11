"""Port of src/app/api/health/cron-runs/cron/__tests__/route.test.ts (4): the cron watch's actor, common.cron_runs_watch.

The route is an actor now (PLAN 4.5): its run function is called with a session and a cron context. The CRON_SECRET 401
case is dropped (no HTTP endpoint, no secret); the 500 a throwing watch answered is a raise, which with_cron_context
records as the run's failure. The watch itself is pinned by tests/events/test_cron_watch.py.
"""

from typing import Any

import dramatiq
import pytest
import structlog
from api.common import jobs
from api.common.cron_context import CronContext, generate_request_id
from api.events.cron import watch
from api.events.cron.watch import CronWatchResult

pytestmark = pytest.mark.asyncio

SESSION: Any = object()


@pytest.fixture
def ctx() -> CronContext:
  return CronContext(request_id=generate_request_id("cron"), log=structlog.get_logger("test/cron-watch"))


class TestCronRunsWatch:
  async def test_runs_the_watch_with_the_session_and_returns_what_it_found(self, monkeypatch: pytest.MonkeyPatch, ctx: CronContext) -> None:
    result = CronWatchResult(timed_out=1, reported_jobs=1, reported_runs=1, mailed=True)
    calls: list[Any] = []

    async def fake(session: Any, log: Any, now: Any = None) -> CronWatchResult:
      calls.append(session)
      return result

    monkeypatch.setattr(watch, "watch_cron_runs", fake)

    assert await jobs.run_cron_watch(SESSION, ctx) == {"data": result.to_dict()}
    assert calls == [SESSION]

  async def test_raises_when_the_watch_itself_throws_so_its_own_run_is_recorded_as_failed(self, monkeypatch: pytest.MonkeyPatch, ctx: CronContext) -> None:
    async def fake(session: Any, log: Any, now: Any = None) -> CronWatchResult:
      raise RuntimeError("boom")

    monkeypatch.setattr(watch, "watch_cron_runs", fake)

    with pytest.raises(RuntimeError, match="boom"):
      await jobs.run_cron_watch(SESSION, ctx)

  async def test_declares_a_limit(self) -> None:
    assert jobs.CRON_WATCH_TIME_LIMIT_MS == 60_000
    actor = dramatiq.get_broker().get_actor("common.cron_runs_watch")
    assert actor.options["time_limit"] == 60_000
