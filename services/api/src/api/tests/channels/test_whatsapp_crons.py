"""Ports of src/app/api/extensions/whatsapp-inbox/{sweep,retention}/cron/__tests__/route.test.ts: the actors
`whatsapp.inbox_sweep` and `whatsapp.inbox_retention`. The sweep and the retention pass are faked, as the TS mocked them.

The rejected cron secret has no counterpart (PLAN 4.5: there is no request to authenticate); its case asserts that the
scheduler fires the actor and that it takes no request."""

from typing import Any
from uuid import UUID, uuid4

import dramatiq
import pytest
from api.ai.call_limit import current_ai_deadline
from api.common import cron_context
from api.common.db.context import current_db_context
from api.integrations.registry import extension_registry
from api.whatsapp import jobs, process_inbound, retention, sweep
from api.whatsapp.sweep import SweepSummary
from api.worker import scheduler_middleware
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLEAN = SweepSummary(
  reclaimedReceived=0,
  reclaimedProcessing=0,
  erroredMaxAttempts=0,
  finalizedAcks=0,
  expiredQuestions=0,
  clearedPins=0,
  outboundFailed24h=0,
  reopenedOrphans=0,
  resentErrorNotices=0,
  deferred=0,
  failedPasses=[],
)
SKIPPED = {"skipped": True, "reason": "extension_disabled", "processed": 0}


class FakeSession:
  def __init__(self) -> None:
    self.commits = 0

  async def commit(self) -> None:
    self.commits += 1


@pytest.fixture
def cron_session(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
  session = FakeSession()

  class Context:
    async def __aenter__(self) -> FakeSession:
      return session

    async def __aexit__(self, *_: Any) -> None:
      return None

  monkeypatch.setattr(jobs, "AsyncSessionMaker", Context)
  return session


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """The registry's answer for whatsapp-inbox, and the ids it was asked for."""
  state: dict[str, Any] = {"extension": object(), "asked": []}

  def get(extension_id: str) -> Any:
    state["asked"].append(extension_id)
    return state["extension"]

  monkeypatch.setattr(extension_registry, "get", get)
  return state


class Pass:
  def __init__(self, summary: Any) -> None:
    self.summary = summary
    self.calls: list[dict[str, Any]] = []
    self.model_stop: float | None = None

  async def __call__(self, _session: Any, **kwargs: Any) -> Any:
    self.calls.append(kwargs)
    self.model_stop = current_ai_deadline()
    return self.summary


@pytest.fixture
def swept(monkeypatch: pytest.MonkeyPatch, cron_session: FakeSession, enabled: dict[str, Any]) -> Pass:
  fake = Pass(CLEAN)
  monkeypatch.setattr(sweep, "run_sweep", fake)
  return fake


@pytest.fixture
def purged(monkeypatch: pytest.MonkeyPatch, cron_session: FakeSession, enabled: dict[str, Any]) -> Pass:
  fake = Pass({"purgedTranscripts": 12, "deletedUnknownSenderMessages": 4, "deletedLinkCodes": 2, "deletedRateCounters": 9, "shreddedRevokedLinks": 1})
  monkeypatch.setattr(retention, "run_retention", fake)
  return fake


@pytest.mark.parametrize(("name", "actor"), [("whatsapp.inbox_sweep", jobs.inbox_sweep), ("whatsapp.inbox_retention", jobs.inbox_retention)])
async def test_the_cron_is_an_actor_on_its_schedule_with_no_request_to_authenticate(name: str, actor: Any) -> None:
  assert [f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers].count(name) == 1
  assert actor.__wrapped__.__code__.co_argcount == 0


class TestSweep:
  async def test_skips_when_the_extension_is_not_in_the_registry(self, swept: Pass, enabled: dict[str, Any]) -> None:
    enabled["extension"] = None
    assert await jobs.run_sweep_cron() == SKIPPED
    assert (enabled["asked"], swept.calls) == (["whatsapp-inbox"], [])

  async def test_runs_the_sweep_and_returns_its_summary_when_enabled(self, swept: Pass, cron_session: FakeSession) -> None:
    swept.summary = {**CLEAN, "reclaimedReceived": 2, "reclaimedProcessing": 1, "finalizedAcks": 1, "expiredQuestions": 1, "outboundFailed24h": 3}
    assert await jobs.run_sweep_cron() == swept.summary
    assert cron_session.commits == 1

  async def test_gives_the_sweep_a_deadline_from_the_runs_start_and_ends_its_model_calls_before_the_job_is_killed(
    self, swept: Pass, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(cron_context, "_now_ms", lambda: 1_000_000)
    await jobs.run_sweep_cron()
    assert swept.calls == [{"deadline_at": 1_200_000}]
    assert swept.model_stop == 1_270_000

  async def test_fails_when_a_pass_could_not_read_its_work(self, swept: Pass, cron_session: FakeSession) -> None:
    # A finished run would say the recovery is running.
    swept.summary = {**CLEAN, "reclaimedProcessing": 1, "failedPasses": ["received"]}
    with pytest.raises(jobs.SweepPassFailed, match="^WhatsApp sweep: received failed$") as failed:
      await jobs.run_sweep_cron()
    assert failed.value.code == "SWEEP_PASS_FAILED"
    # What the other passes did is still reported, and kept.
    assert (failed.value.data["reclaimedProcessing"], failed.value.data["failedPasses"]) == (1, ["received"])
    assert cron_session.commits == 1


class TestRetention:
  async def test_skips_when_the_extension_is_not_in_the_registry(self, purged: Pass, enabled: dict[str, Any]) -> None:
    enabled["extension"] = None
    assert await jobs.run_retention_cron() == SKIPPED
    assert (enabled["asked"], purged.calls) == (["whatsapp-inbox"], [])

  async def test_runs_the_retention_pass_and_returns_its_summary_when_enabled(self, purged: Pass, cron_session: FakeSession) -> None:
    assert await jobs.run_retention_cron() == purged.summary
    assert cron_session.commits == 1


async def test_the_webhooks_rows_are_processed_by_an_actor_that_is_never_retried(cron_session: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
  runs: list[tuple[Any, ...]] = []

  async def run(session: Any, message_ids: list[UUID], *, company_selected_via: str | None) -> None:
    runs.append((session, message_ids, company_selected_via, current_db_context(AsyncSession())))

  monkeypatch.setattr(process_inbound, "run_inbound_processing", run)
  message = uuid4()
  actor = dramatiq.get_broker().get_actor(process_inbound.PROCESS_ACTOR)
  assert actor.options["max_retries"] == 0
  await jobs.process_inbound_rows.__wrapped__([str(message)], "button")  # type: ignore[attr-defined]
  [(session, message_ids, via, context)] = runs
  assert (session, message_ids, via) == (cron_session, [message], "button")
  assert (context.actor_type, context.actor_label) == ("system", "whatsapp-inbound")
