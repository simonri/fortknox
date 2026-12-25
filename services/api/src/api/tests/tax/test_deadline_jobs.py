"""Ports of the cron route tests: src/app/api/deadlines/status/cron/__tests__/route.test.ts and
tax-deadlines/cron/__tests__/route.test.ts. Their 401 cases have no counterpart: the jobs have no HTTP door."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import dramatiq
import pytest
from api.deadlines import jobs
from api.events.cron.scheduled_jobs import SCHEDULED_JOBS
from api.tax import deadline_generator
from api.tax.deadline_generator import BackfillPass, EuTradePass, NewYearPass
from api.tests.tax.conftest import Clock, Database, utc
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

STARTED_AT = 1_800_000_000_000.0


@pytest.fixture
def job_sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The jobs' own sessions are the test's; answers the commits."""
  commits: list[str] = []

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *_args: Any) -> None:
      return None

  async def commit() -> None:
    commits.append("commit")

  monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(session, "commit", commit)
  monkeypatch.setattr("api.common.cron_context._now_ms", lambda: STARTED_AT)
  return commits


def test_both_run_as_scheduled_actors_and_no_route_serves_them(app: FastAPI) -> None:
  scheduled = {job.path: job.schedule for job in SCHEDULED_JOBS}
  for name, path, schedule in (
    ("deadlines.status", "/api/deadlines/status/cron", "0 6 * * *"),
    ("deadlines.tax_deadlines", "/api/tax-deadlines/cron", "0 0 * * *"),
  ):
    assert name in dramatiq.get_broker().get_declared_actors()
    assert scheduled[path] == schedule
  assert not [r for r in app.routes if "deadlines" in getattr(r, "path", "") and "cron" in getattr(r, "path", "")]


@pytest.mark.asyncio
class TestTheDailyStatuses:
  async def test_reports_what_was_updated(self, db: Database, company: UUID, job_sessions: list[str], clock: Clock) -> None:
    await db.deadline(company, due_date="2026-11-01")
    await db.deadline(company, due_date="2026-11-20")
    await db.deadline(company, due_date="2026-11-21")
    result = await jobs.refresh_deadline_statuses()
    assert (result.updated, result.newly_overdue, result.newly_action_needed) == (3, 1, 2)
    assert job_sessions == ["commit"]

  async def test_fails_the_run_when_an_update_failed_and_keeps_the_other(
    self, db: Database, company: UUID, job_sessions: list[str], clock: Clock, broken_statement: Callable[[str], None]
  ) -> None:
    due = await db.deadline(company, due_date="2026-11-20")
    broken_statement("status = 'overdue'")
    with pytest.raises(RuntimeError, match="Deadline status update failed"):
      await jobs.refresh_deadline_statuses()
    row = await db.one("deadlines", due)
    assert row is not None and row["status"] == "action_needed"
    assert job_sessions == ["commit"]


class Passes:
  """The three generator passes, recorded in call order with their deadline."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, float | None]] = []
    self.new_year: Any = NewYearPass(users_processed=4, total_created=30)
    self.backfill: Any = BackfillPass(companies_scanned=4, companies_repaired=1, total_created=5)
    self.eu_trade: Any = EuTradePass(companies_checked=2, companies_moved=1)


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch, job_sessions: list[str]) -> Passes:
  recorded = Passes()

  def fake(name: str) -> Any:
    async def run(_open_session: Any, *, deadline: float | None = None) -> Any:
      recorded.calls.append((name, deadline))
      answer = getattr(recorded, name)
      if isinstance(answer, Exception):
        raise answer
      return answer

    return run

  monkeypatch.setattr(deadline_generator, "generate_new_year_deadlines", fake("new_year"))
  monkeypatch.setattr(deadline_generator, "backfill_missing_tax_deadlines", fake("backfill"))
  monkeypatch.setattr(deadline_generator, "align_yearly_vat_deadlines_with_books", fake("eu_trade"))
  return recorded


@pytest.mark.asyncio
class TestTheNightlyRepair:
  async def test_repairs_every_day_then_reads_the_books_within_one_run_budget(self, passes: Passes, clock: Clock) -> None:
    summary = await jobs.repair_tax_deadlines()
    assert passes.calls == [("backfill", STARTED_AT + 240_000), ("eu_trade", STARTED_AT + 240_000)]
    assert summary == {
      "isAnnualRun": False,
      "usersProcessed": 0,
      "companiesScanned": 4,
      "companiesRepaired": 1,
      "companiesNotReached": 0,
      "totalCreated": 5,
      "euTradeCompaniesChecked": 2,
      "euTradeCompaniesMoved": 1,
      "euTradeCompaniesNotReached": 0,
    }

  async def test_a_failed_eu_trade_pass_is_logged_and_the_run_still_answers(self, passes: Passes, clock: Clock) -> None:
    passes.eu_trade = RuntimeError("statement timeout")
    with capture_logs() as logs:
      summary = await jobs.repair_tax_deadlines()
    assert (summary["companiesRepaired"], summary["euTradeCompaniesChecked"]) == (1, 0)
    assert "helårsmoms EU-trade pass failed" in [entry["event"] for entry in logs if entry["log_level"] == "error"]

  @pytest.mark.parametrize("name", ["backfill", "new_year"])
  async def test_a_failed_repair_or_annual_pass_fails_the_run(self, passes: Passes, clock: Clock, name: str) -> None:
    clock.at("2027-01-02T09:00:00Z")
    setattr(passes, name, RuntimeError("connection reset"))
    with pytest.raises(RuntimeError, match="connection reset"):
      await jobs.repair_tax_deadlines()
    assert passes.calls[-1][0] == name

  async def test_companies_not_reached_are_reported_as_one_error(self, passes: Passes, clock: Clock) -> None:
    passes.backfill = BackfillPass(companies_scanned=9, companies_repaired=3, total_created=12, companies_not_reached=6)
    with capture_logs() as logs:
      summary = await jobs.repair_tax_deadlines()
    assert summary["companiesNotReached"] == 6
    [error] = [entry for entry in logs if entry["log_level"] == "error"]
    assert (error["error"], error["companiesNotReached"], error["companiesScanned"]) == ("tax deadline run out of time", 6, 9)

  @pytest.mark.parametrize(
    ("instant", "annual"),
    [("2027-01-02T00:00:00Z", True), ("2027-01-01T23:30:00Z", True), ("2027-01-02T23:30:00Z", False), ("2027-01-01T22:30:00Z", False)],
  )
  async def test_the_whole_horizon_is_generated_on_the_swedish_2_january(self, passes: Passes, clock: Clock, instant: str, annual: bool) -> None:
    clock.at(instant)
    summary = await jobs.repair_tax_deadlines()
    assert summary["isAnnualRun"] is annual
    assert ("new_year" in [name for name, _ in passes.calls]) is annual
    assert (summary["usersProcessed"], summary["totalCreated"]) == ((4, 35) if annual else (0, 5))


@pytest.mark.asyncio
async def test_the_whole_run_repairs_a_company_in_its_own_transaction(
  session: AsyncSession, db: Database, company: UUID, job_sessions: list[str], clock: Clock
) -> None:
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  await db.settings(company, f_skatt=True, vat_registered=False, fiscal_year_start_month=1)
  summary = await jobs.repair_tax_deadlines()
  generated = await db.deadlines(company)
  assert summary["companiesRepaired"] == 1 and summary["totalCreated"] == len(generated) > 0
  again = await jobs.repair_tax_deadlines()
  assert (again["companiesRepaired"], again["totalCreated"]) == (0, 0)
  assert utc("2026-11-17T10:00:00Z").date().isoformat() <= min(generated.values())
