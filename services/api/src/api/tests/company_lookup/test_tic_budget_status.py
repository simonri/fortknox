"""The ops read of the TIC budget and its daily job (port of src/lib/tic-budget/__tests__/status.test.ts and
src/app/api/extensions/tic/budget/cron/__tests__/route.test.ts), over the real counters. The refused cron secret has no counterpart (PLAN
4.5): its case asserts that the scheduler fires the actor and that no route serves it."""

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from api.common import cron_context
from api.company_lookup import jobs
from api.company_lookup.tic_budget.status import read_tic_budget_status, read_tic_purpose_spent, read_tic_upstream_limits
from api.integrations.registry import ExtensionRegistry
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.company_lookup.tic_harness import PROXY_URL, Lens, sessions_of
from api.worker import scheduler_middleware
from api.worker.cron_placeholders import crontab_trigger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 28, 10, tzinfo=UTC)
NOV = datetime(2026, 11, 19, 18, tzinfo=UTC)


@pytest.fixture(autouse=True)
def default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
  for name in type(settings).model_fields:
    if name.startswith(("TIC_BUDGET_", "TIC_MONTHLY_", "TIC_MCP_")):
      monkeypatch.setattr(settings, name, "")


async def count(session: AsyncSession, cycle_start: str = "2026-10-22", provider: str = "tic", **calls: int) -> None:
  for purpose, n in calls.items():
    await session.execute(
      text("INSERT INTO external_call_budget (provider, cycle_start, purpose, calls) VALUES (:p, CAST(CAST(:c AS text) AS date), :u, :n)"),
      {"p": provider, "c": cycle_start, "u": purpose, "n": n},
    )


async def break_the_counters(session: AsyncSession) -> None:
  await session.execute(text("ALTER TABLE external_call_budget RENAME TO gone"))


class TestReadTicUpstreamLimits:
  async def test_reads_the_free_health_endpoint_with_the_proxy_secret(self, lens: Lens, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TIC_API_PROXY_SECRET", "s3cret")
    lens.answer(200, {"limits": {"rateLimit": 3000, "rateLimitRemaining": "2400", "rateLimitReset": "2026-11-22"}})
    assert await read_tic_upstream_limits() == {"rateLimit": 3000, "rateLimitRemaining": 2400, "rateLimitReset": "2026-11-22"}
    [(url, init)] = lens.calls
    assert url == f"{PROXY_URL}?endpoint=%2Ffree%2Fhealth"
    assert init["headers"] == {"Accept": "application/json", "x-proxy-secret": "s3cret"}

  @pytest.mark.parametrize(
    ("body", "limits"),
    [
      ({"rateLimit": 3000, "rateLimitRemaining": 10, "rateLimitReset": 1_795_000_000}, (3000, 10, 1_795_000_000)),
      ({"limits": {"rateLimit": True, "rateLimitRemaining": " ", "rateLimitReset": True}}, (None, None, None)),
      ([], (None, None, None)),
    ],
  )
  async def test_reads_limits_without_the_wrapper_and_only_what_is_a_number(self, lens: Lens, body: Any, limits: tuple[Any, ...]) -> None:
    lens.answer(200, body)
    assert tuple((await read_tic_upstream_limits() or {}).values()) == limits

  async def test_is_none_when_the_proxy_is_unconfigured_down_or_answers_garbage(self, lens: Lens, monkeypatch: pytest.MonkeyPatch) -> None:
    lens.answer(502, "nope")
    assert await read_tic_upstream_limits() is None
    lens.answers = []
    lens.answer(200, "nope")
    assert await read_tic_upstream_limits() is None
    lens.answers = []
    lens.answer(200, None)
    assert await read_tic_upstream_limits() is None
    lens.answers = []
    lens.fail(RuntimeError("down"))
    assert await read_tic_upstream_limits() is None
    monkeypatch.setattr(settings, "TIC_API_PROXY_URL", "")
    assert await read_tic_upstream_limits() is None
    assert len(lens.calls) == 4


class TestReadTicBudgetStatus:
  async def test_puts_our_counters_next_to_tics_count_and_reports_the_gap(self, lens: Lens, session: AsyncSession) -> None:
    lens.answer(200, {"limits": {"rateLimit": 3000, "rateLimitRemaining": 2000, "rateLimitReset": None}})
    await count(session, _total=700, composer=500, onboarding_lookup=200)
    # Another cycle's and another provider's calls are not this one's.
    await count(session, "2026-09-22", _total=2900)
    await count(session, provider="other", _total=1, profile=1)
    status = await read_tic_budget_status(session, NOW)
    assert (status["configured"], status["cycleStart"], status["unattributed"]) == (True, "2026-10-22", 300)
    assert status["local"] == {
      "total": 700,
      "byPurpose": {"onboarding_lookup": 200, "composer": 500, "refresh": 0, "mcp_lookup": 0, "profile": 0, "other": 0},
    }
    assert status["caps"]["onboardingReserve"] == 500

  async def test_leaves_the_gap_unknown_when_either_side_is_missing(self, lens: Lens, session: AsyncSession) -> None:
    lens.fail(RuntimeError("down"))
    await break_the_counters(session)
    status = await read_tic_budget_status(session, NOW)
    assert (status["local"], status["upstream"], status["unattributed"]) == (None, None, None)


class TestReadTicPurposeSpent:
  async def test_is_spent_once_the_total_reaches_what_a_non_priority_purpose_may_use(self, session: AsyncSession) -> None:
    await count(session, _total=2661, refresh=275)
    sessions = sessions_of(session)
    assert await read_tic_purpose_spent("refresh", sessions, NOV) == {"spent": True, "resumesOn": "2026-11-22"}
    # The onboarding lookup may still spend the reserve.
    assert await read_tic_purpose_spent("onboarding_lookup", sessions, NOV) == {"spent": False, "resumesOn": "2026-11-22"}

  async def test_is_spent_when_the_purpose_cap_is_reached_under_the_total(self, session: AsyncSession) -> None:
    await count(session, _total=1300, composer=1200)
    sessions = sessions_of(session)
    assert await read_tic_purpose_spent("composer", sessions, NOV) == {"spent": True, "resumesOn": "2026-11-22"}
    assert await read_tic_purpose_spent("refresh", sessions, NOV) == {"spent": False, "resumesOn": "2026-11-22"}

  async def test_claims_nothing_when_the_counters_cannot_be_read_or_there_is_no_database(self, session: AsyncSession) -> None:
    await break_the_counters(session)
    assert await read_tic_purpose_spent("refresh", sessions_of(session), NOV) is None
    assert await read_tic_purpose_spent("refresh", None, NOV) is None


def budget_status(**overrides: Any) -> dict[str, Any]:
  return {
    "configured": True,
    "cycleStart": "2026-10-22",
    "caps": {},
    "local": {"total": 700, "byPurpose": {}},
    "upstream": {"rateLimit": 3000, "rateLimitRemaining": 2300, "rateLimitReset": None},
    "unattributed": 0,
    **overrides,
  }


class TestTheDailyJob:
  @pytest.fixture
  def status(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    spy = AsyncSpy(budget_status())
    monkeypatch.setattr(jobs, "read_tic_budget_status", spy)
    monkeypatch.setattr(jobs, "AsyncSessionMaker", sessions_of(session))
    return spy

  async def test_is_a_scheduled_actor_not_a_route(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/extensions/tic/budget/cron")).status_code == 404
    [trigger] = [t for f, t in scheduler_middleware.cron_triggers if f.__self__.actor_name == "company_lookup.tic_budget"]
    assert str(trigger) == str(crontab_trigger("20 6 * * *"))

  async def test_skips_when_the_tic_extension_is_not_enabled(self, status: AsyncSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cron_context, "extension_registry", ExtensionRegistry())
    answer: Any = await jobs.run_tic_budget_cron()
    assert answer["skipped"] is True
    assert status.calls == []

  @pytest.mark.usefixtures("tic_registered")
  async def test_answers_the_status_and_raises_no_alert_when_healthy(self, status: AsyncSpy) -> None:
    with capture_logs() as logs:
      assert await jobs.run_tic_budget_cron() == budget_status()
    assert [entry for entry in logs if entry["log_level"] == "warning"] == []

  @pytest.mark.usefixtures("tic_registered")
  async def test_alerts_on_a_low_quota_and_on_calls_the_budget_did_not_count(self, status: AsyncSpy) -> None:
    status.answer = budget_status(upstream={"rateLimit": 3000, "rateLimitRemaining": 120, "rateLimitReset": None}, unattributed=2100)
    with capture_logs() as logs:
      await jobs.run_tic_budget_cron()
    alerts = {entry["event"]: entry for entry in logs if entry.get("alert") is True}
    assert set(alerts) == {"tic quota low", "tic calls not counted by the budget"}
    assert alerts["tic quota low"]["remaining"] == 120
    assert alerts["tic calls not counted by the budget"]["unattributed"] == 2100

  @pytest.mark.usefixtures("tic_registered")
  async def test_an_unreadable_health_endpoint_is_a_warning_not_an_alert(self, status: AsyncSpy) -> None:
    status.answer = budget_status(upstream=None, unattributed=None)
    with capture_logs() as logs:
      await jobs.run_tic_budget_cron()
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert warning["event"] == "tic health endpoint unreadable"
    assert "alert" not in warning
