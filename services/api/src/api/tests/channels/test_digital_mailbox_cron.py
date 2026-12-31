"""Port of src/app/api/digital-mailboxes/cron/__tests__/route.test.ts: the actor `notifications.digital_mailboxes`, its two passes
faked as the TS mocked them. The rejected cron secret has no counterpart (PLAN 4.5); its case asserts that the scheduler fires the
actor and that it takes no request."""

from typing import Any

import pytest
from api.common.db.context import current_db_context
from api.notifications import jobs
from api.notifications.digital_mailboxes import connect, sweep
from api.worker import scheduler_middleware
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

QUIET = {"connections": 0, "activated": 0, "filed": 0, "failed": 0, "deferred": 0, "errors": []}
NOBODY = {"checked": 0, "activated": 0, "rejected": 0, "deferred": 0, "errors": []}


class Run:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.steps: list[str] = []
    self.swept: dict[str, Any] = QUIET
    self.senders: dict[str, Any] = NOBODY
    self.budgets: list[float] = []
    self.actor: Any = None
    run = self

    class Session:
      async def __aenter__(self) -> "Session":
        return self

      async def __aexit__(self, *_: Any) -> None:
        return None

      async def commit(self) -> None:
        run.steps.append("commit")

    async def swept(_session: Any, **_: Any) -> dict[str, Any]:
      run.steps.append("sweep")
      run.actor = current_db_context(AsyncSession())
      return run.swept

    async def checked(_session: Any, *, budget_ms: float, **_: Any) -> dict[str, Any]:
      run.steps.append("senders")
      run.budgets.append(budget_ms)
      return run.senders

    monkeypatch.setattr(jobs, "AsyncSessionMaker", Session)
    monkeypatch.setattr(sweep, "sweep_digital_mailboxes", swept)
    monkeypatch.setattr(connect, "check_pending_sender_requests", checked)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Run:
  return Run(monkeypatch)


async def test_the_cron_is_an_actor_on_its_schedule_with_no_request_to_authenticate() -> None:
  assert [f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers].count("notifications.digital_mailboxes") == 1
  assert jobs.digital_mailboxes.__wrapped__.__code__.co_argcount == 0  # type: ignore[attr-defined]


async def test_runs_the_sweep_and_reports_its_summary(run: Run) -> None:
  run.swept = {"connections": 2, "activated": 1, "filed": 3, "failed": 0, "deferred": 0, "errors": []}
  assert await jobs.run_digital_mailboxes_cron() == {**run.swept, "errors": 0, "sender_requests": {**NOBODY, "errors": 0}}
  assert (run.actor.actor_type, run.actor.actor_label) == ("cron", "cron.digital_mailboxes")


async def test_asks_about_sender_access_requests_that_wait_for_the_provider_after_the_sweep(run: Run) -> None:
  error = {"companyId": "c", "provider": "kivra", "reason": "x"}
  run.swept = {**QUIET, "errors": [error, error]}
  run.senders = {**NOBODY, "checked": 3, "activated": 1, "errors": [error]}
  answered = await jobs.run_digital_mailboxes_cron()
  # What the sweep filed is kept whatever the second pass meets.
  assert run.steps == ["sweep", "commit", "senders", "commit"]
  # Bounded by what is left of the run (300 s), less a started request's timeouts; the start is rounded to a millisecond.
  [budget] = run.budgets
  assert 200_000 < budget <= 255_001
  assert answered["sender_requests"] == {"checked": 3, "activated": 1, "rejected": 0, "deferred": 0, "errors": 1}
  assert answered["errors"] == 2
