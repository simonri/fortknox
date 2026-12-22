"""The parties crons of parties.api.04:

- src/app/api/customers/personal-number-repair/cron/__tests__/route.test.ts (6 cases)
- src/app/api/vendor-logos/cron/__tests__/route.test.ts (5 cases)

Each suite's CRON_SECRET case has no counterpart: a Fortknox cron is a Dramatiq actor with no request to authenticate
(PLAN 4.5). What a route answered is the actor body's return value; a 500 is a raise.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from api.common import cron_context
from api.customers import jobs as customer_jobs
from api.customers.org_number_repair import OrgNumberRepairRun
from api.parties import jobs
from api.settings import settings
from api.worker import broker, scheduler_middleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

UNWRITTEN = "customer personal number repair could not write some rows"


def ms(iso: str) -> int:
  return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp() * 1000)


@pytest.fixture
def session_maker(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> type:
  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *args: Any) -> None:
      return None

  async def commit() -> None:
    await session.flush()

  monkeypatch.setattr(session, "commit", commit)
  return SessionContext


def set_now(monkeypatch: pytest.MonkeyPatch, iso: str) -> int:
  now = ms(iso)
  monkeypatch.setattr(cron_context, "_now_ms", lambda: float(now))
  return now


COUNTS: Any = {"move": 1, "clear_same": 0, "clear_differ": 0, "skip_unreadable": 0, "skip_not_personal_number": 0}


class TestPersonalNumberRepair:
  @pytest.fixture
  def repair(self, monkeypatch: pytest.MonkeyPatch, session_maker: type) -> dict[str, Any]:
    state: dict[str, Any] = {"run": OrgNumberRepairRun(individuals=1, companies=1, counts=COUNTS, written=1), "calls": []}

    async def run(_session: Any, **kwargs: Any) -> OrgNumberRepairRun:
      state["calls"].append(kwargs)
      return state["run"]

    monkeypatch.setattr(customer_jobs, "AsyncSessionMaker", session_maker)
    monkeypatch.setattr(customer_jobs, "repair_individual_org_numbers", run)
    return state

  async def test_writes_the_repair_stops_writing_200_s_in_and_answers_the_counts(
    self, repair: dict[str, Any], monkeypatch: pytest.MonkeyPatch, session: AsyncSession
  ) -> None:
    start = set_now(monkeypatch, "2026-11-13T09:00:00")
    assert await customer_jobs.repair_personal_numbers() == repair["run"]
    assert repair["calls"] == [
      {"apply": True, "deadline": start + 200_000, "actor_label": "cron customer-personal-number-repair", "checkpoint": session.commit}
    ]
    assert broker.get_actor("customers.personal_number_repair").options["time_limit"] == 300_000

  async def test_has_no_schedule_as_every_database_has_the_check_validated(self, session: AsyncSession) -> None:
    assert "customers.personal_number_repair" not in {f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers}
    validated = await session.execute(text("SELECT convalidated FROM pg_constraint WHERE conname = 'customers_individual_no_org_number'"))
    assert validated.scalar_one() is True

  @pytest.mark.parametrize(
    ("at", "level"),
    [
      ("2026-11-13T06:00:04", "error"),
      # A warning on every other run: one error a day, not 288.
      ("2026-11-13T06:05:02", "warning"),
      ("2026-11-13T05:55:03", "warning"),
      ("2026-11-13T12:00:01", "warning"),
    ],
  )
  async def test_rows_it_could_not_write_are_one_error_a_day_with_their_codes(
    self, repair: dict[str, Any], monkeypatch: pytest.MonkeyPatch, at: str, level: str
  ) -> None:
    repair["run"].failed = {"23514": 2, "P0001": 1}
    set_now(monkeypatch, at)
    with capture_logs() as logs:
      assert await customer_jobs.repair_personal_numbers() == repair["run"]
    [line] = [entry for entry in logs if entry["event"] == UNWRITTEN]
    assert line["log_level"] == level
    assert {k: line[k] for k in ("unwritten", "failedByCode", "written", "counts")} == {
      "unwritten": 3,
      "failedByCode": {"23514": 2, "P0001": 1},
      "written": 1,
      "counts": COUNTS,
    }

  async def test_logs_no_error_for_a_run_whose_writes_all_went_through(self, repair: dict[str, Any]) -> None:
    with capture_logs() as logs:
      await customer_jobs.repair_personal_numbers()
    assert [entry for entry in logs if entry["log_level"] in ("error", "warning")] == []

  async def test_fails_the_run_when_the_last_written_row_got_no_audit_row(self, repair: dict[str, Any]) -> None:
    repair["run"].stopped, repair["run"].audit_error = "audit_failed", "42501"
    with pytest.raises(RuntimeError, match=r"audit_log insert failed \(42501\) after 1 written"):
      await customer_jobs.repair_personal_numbers()


SUMMARY = {
  "collected": 0,
  "queued": 0,
  "read": None,
  "due": 2,
  "found": 1,
  "missing": 1,
  "blocked": 0,
  "excluded": 0,
  "retry": 0,
  "failed": 0,
  "deferred": 0,
}


class TestVendorLogos:
  @pytest_asyncio.fixture
  async def logos(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, session_maker: type) -> dict[str, Any]:
    state: dict[str, Any] = {"calls": [], "error": None}

    async def run(_session: AsyncSession, *, collect: bool) -> dict[str, Any]:
      state["calls"].append(collect)
      if state["error"]:
        raise state["error"]
      return SUMMARY

    state["run"] = jobs.vendor_logos_run.run_vendor_logos
    monkeypatch.setattr(jobs, "AsyncSessionMaker", session_maker)
    monkeypatch.setattr(jobs.vendor_logos_run, "run_vendor_logos", run)
    monkeypatch.setattr(settings, "VENDOR_LOGOS_FETCH", "true")
    await session.execute(text("DELETE FROM vendor_logos"))
    return state

  @pytest.mark.parametrize("value", ["", "0", "false", "yes"])
  async def test_does_nothing_while_vendor_logos_fetch_is_off(self, logos: dict[str, Any], monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(settings, "VENDOR_LOGOS_FETCH", value)
    assert await jobs.fetch_vendor_logos() == {"success": True, "skipped": True, "reason": "VENDOR_LOGOS_FETCH off"}
    assert logos["calls"] == []

  async def test_runs_collecting_on_the_first_run_and_answers_counts_only(self, logos: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    set_now(monkeypatch, "2026-10-17T10:20:00")
    answer = await jobs.fetch_vendor_logos()
    assert logos["calls"] == [True]
    assert answer == {"success": True, "collect": True, **{k: v for k, v in SUMMARY.items() if k != "read"}}

  async def test_only_fetches_outside_the_daily_collect_hour_once_domains_are_queued(
    self, logos: dict[str, Any], session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "VENDOR_LOGOS_FETCH", " 1 ")
    await session.execute(text("INSERT INTO vendor_logos (domain) VALUES ('example.se')"))
    for at in ("2026-10-17T10:20:00", "2026-10-17T03:20:00"):
      set_now(monkeypatch, at)
      await jobs.fetch_vendor_logos()
    assert logos["calls"] == [False, True]

  async def test_fails_without_the_error_text_when_the_run_fails(self, logos: dict[str, Any]) -> None:
    logos["error"] = RuntimeError("vendor_logos due read failed")
    with capture_logs() as logs, pytest.raises(RuntimeError, match=r"^vendor logos run failed$"):
      await jobs.fetch_vendor_logos()
    assert [entry["error"] for entry in logs if entry["event"] == "vendor logos run failed"] == ["vendor_logos due read failed"]

  async def test_runs_the_real_run_over_the_due_domains(self, logos: dict[str, Any], session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs.vendor_logos_run, "run_vendor_logos", logos["run"])
    set_now(monkeypatch, "2026-10-17T10:20:00")
    # An excluded domain, so no website is contacted.
    await session.execute(text("INSERT INTO vendor_logos (domain) VALUES ('fortnox.se')"))
    answer = await jobs.fetch_vendor_logos()
    assert (answer["collect"], answer["due"], answer["excluded"]) == (False, 1, 1)
    assert (await session.execute(text("SELECT status FROM vendor_logos"))).scalar_one() == "excluded"
