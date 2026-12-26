"""The weekly ledger invariant scan (`sie.invariants`) and the checks it runs (port of
src/lib/import/__tests__/sie-import-invariants.test.ts), and the minute worker (src/app/api/import/sie/worker/cron/__tests__/route.test.ts,
which also ran the scan's route). The job check reads real rows;
the duplicate check's pages are named by the test, the SQL having its own in test_pg_register_and_sie_reads.py."""

import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import dramatiq
import pytest
from api.bookkeeping import sie_duplicate_vouchers
from api.common.cron_context import CronContext
from api.invoices import service as invoices
from api.models.user import User
from api.sie import import_invariants, jobs, service
from api.sie.import_invariants import DUPLICATE_SCAN_COMPANY_PAGE, CheckFailure, check_failure, scan_sie_import_duplicate_vouchers
from api.tests.fixtures.pg import insert_fiscal_period
from api.worker import scheduler_middleware
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class StatementTimeoutError(Exception):
  sqlstate = "57014"


TIMEOUT = DBAPIError("SELECT 1", {}, StatementTimeoutError("canceling statement due to statement timeout"))


def _page(**values: Any) -> dict[str, Any]:
  return {
    "companies_checked": 1,
    "last_company_id": "company-1",
    "done": False,
    "duplicate_groups": 0,
    "extra_vouchers": 0,
    "duplicate_samples": [],
    "legacy_duplicate_groups": 0,
    "legacy_extra_vouchers": 0,
    **values,
  }


def _sample(n: int) -> dict[str, Any]:
  return {"company_id": f"company-{n}", "n": 2}


class Pages:
  """The duplicate check's answers in order, and the page each call asked for."""

  def __init__(self) -> None:
    self.answers: list[Any] = []
    self.calls: list[tuple[Any, Any]] = []

  async def check(self, session: Any, after: Any = None, limit: Any = None) -> dict[str, Any]:
    self.calls.append((after, limit))
    answer = self.answers[len(self.calls) - 1]
    if isinstance(answer, Exception):
      raise answer
    return answer


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> Pages:
  fake = Pages()
  monkeypatch.setattr(sie_duplicate_vouchers, "check_sie_import_duplicate_vouchers", fake.check)
  return fake


class TestScan:
  async def _scan(self, session: AsyncSession, *, deadline: float | None = None, now: Callable[[], float] | None = None) -> Any:
    options = {"now": now} if now else {}
    return await scan_sie_import_duplicate_vouchers(session, deadline=deadline or time.time() * 1000 + 60_000, **options)

  async def test_walks_the_company_pages_in_order_and_sums_them(self, session: AsyncSession, pages: Pages) -> None:
    pages.answers = [
      _page(
        companies_checked=500,
        last_company_id="company-500",
        duplicate_groups=1,
        extra_vouchers=2,
        duplicate_samples=[_sample(3)],
        legacy_duplicate_groups=3424,
        legacy_extra_vouchers=3424,
      ),
      _page(
        companies_checked=120,
        last_company_id="company-620",
        done=True,
        duplicate_groups=2,
        extra_vouchers=2,
        duplicate_samples=[_sample(510), _sample(600)],
        legacy_duplicate_groups=1437,
        legacy_extra_vouchers=1440,
      ),
    ]
    scan = await self._scan(session)
    assert pages.calls == [(None, DUPLICATE_SCAN_COMPANY_PAGE), ("company-500", DUPLICATE_SCAN_COMPANY_PAGE)]
    assert (scan.duplicate_groups, scan.extra_vouchers) == (3, 4)
    assert (scan.legacy_duplicate_groups, scan.legacy_extra_vouchers) == (4861, 4864)
    assert scan.duplicate_samples == [_sample(3), _sample(510), _sample(600)]
    assert (scan.companies_checked, scan.last_company_id, scan.finished, scan.stopped, scan.failure) == (620, "company-620", True, None, None)

  async def test_keeps_the_first_20_samples_in_page_order(self, session: AsyncSession, pages: Pages) -> None:
    first, second = [_sample(i) for i in range(15)], [_sample(100 + i) for i in range(15)]
    pages.answers = [
      _page(last_company_id="company-a", duplicate_groups=15, duplicate_samples=first),
      _page(last_company_id="company-b", done=True, duplicate_groups=15, duplicate_samples=second),
    ]
    scan = await self._scan(session)
    assert (scan.duplicate_groups, scan.duplicate_samples) == (30, [*first, *second[:5]])

  async def test_starts_no_page_once_the_budget_is_spent(self, session: AsyncSession, pages: Pages) -> None:
    pages.answers = [_page(companies_checked=500, last_company_id=f"company-{i}") for i in range(9)]
    scan = await self._scan(session, deadline=100_000, now=lambda: len(pages.calls) * 40_000)
    assert len(pages.calls) == 3
    assert (scan.finished, scan.stopped, scan.companies_checked, scan.last_company_id) == (False, "run_budget", 1500, "company-2")

  async def test_stops_at_a_failed_page_and_keeps_the_ones_before(self, session: AsyncSession, pages: Pages) -> None:
    pages.answers = [_page(companies_checked=500, last_company_id="company-500", duplicate_groups=1, extra_vouchers=1), TIMEOUT]
    scan = await self._scan(session)
    assert (scan.finished, scan.stopped, scan.companies_checked, scan.last_company_id) == (False, "page_failed", 500, "company-500")
    assert (scan.duplicate_groups, scan.extra_vouchers) == (1, 1)
    assert scan.failure == CheckFailure("57014", "canceling statement due to statement timeout")

  async def test_never_asks_for_the_same_page_twice(self, session: AsyncSession, pages: Pages) -> None:
    pages.answers = [_page(), _page()]
    scan = await self._scan(session)
    assert (len(pages.calls), scan.finished, scan.stopped, scan.last_company_id) == (2, False, "no_progress", "company-1")

  async def test_finishes_on_an_empty_last_page(self, session: AsyncSession, pages: Pages) -> None:
    pages.answers = [_page(companies_checked=0, last_company_id=None, done=True)]
    scan = await self._scan(session)
    assert (scan.finished, scan.stopped, scan.companies_checked, scan.last_company_id) == (True, None, 0, None)


async def test_check_failure_keeps_the_sqlstate_apart_from_the_message() -> None:
  assert check_failure(TIMEOUT) == CheckFailure("57014", "canceling statement due to statement timeout")
  assert check_failure(ValueError("fetch failed")) == CheckFailure(None, "fetch failed")


async def _job(session: AsyncSession, company: UUID, user: User, period: UUID, state: str, **values: Any) -> UUID:
  row = {
    "company_id": company,
    "user_id": user.id,
    "filename": "bok.se",
    "file_hash": uuid4().hex,
    "sie_type": 4,
    "status": "completed" if state == "completed" else "pending",
    "fiscal_period_id": period,
    "job_kind": "import",
    "job_phase": "vouchers",
    "job_state": state,
    **values,
  }
  statement = f"INSERT INTO sie_imports ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)}) RETURNING id"
  return (await session.execute(text(statement), row)).scalar_one()


async def _hold(session: AsyncSession, period: UUID, job: UUID) -> None:
  await session.execute(text("UPDATE fiscal_periods SET import_hold = :j WHERE id = :p"), {"j": job, "p": period})


async def _year(session: AsyncSession, company: UUID, user: User, year: int) -> UUID:
  return await insert_fiscal_period(session, user.id, company, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))


class TestJobInvariants:
  async def test_counts_nothing_without_jobs(self, session: AsyncSession, company: UUID) -> None:
    assert await import_invariants.check_sie_import_job_invariants(session) == {
      "missing_holds": 0,
      "stale_holds": 0,
      "paused_jobs": 0,
      "expired_leases": 0,
      "oldest_unresolved": None,
    }

  async def test_counts_holds_paused_jobs_and_expired_leases(self, session: AsyncSession, company: UUID, user: User) -> None:
    now = datetime.now(UTC)
    years = [await _year(session, company, user, year) for year in (2021, 2022, 2023, 2024)]
    # Holds its year, its lease only just run out.
    held = await _job(session, company, user, years[0], "running", lease_until=now - timedelta(minutes=5), created_at=now - timedelta(days=2))
    await _hold(session, years[0], held)
    # Waits for the import it replaces, which holds the year.
    await _job(session, company, user, years[0], "queued", supersedes_import_id=held, lease_until=now - timedelta(minutes=20))
    # Holds nothing.
    await _job(session, company, user, years[1], "paused", lease_until=now - timedelta(minutes=11))
    # Done, but still holding.
    await _hold(session, years[2], await _job(session, company, user, years[2], "completed", created_at=now - timedelta(days=9)))

    found = await import_invariants.check_sie_import_job_invariants(session)
    oldest = datetime.fromisoformat(found.pop("oldest_unresolved"))
    assert found == {"missing_holds": 1, "stale_holds": 1, "paused_jobs": 1, "expired_leases": 2}
    assert oldest == now - timedelta(days=2)


HEALTHY = {"missing_holds": 0, "stale_holds": 0, "paused_jobs": 0, "expired_leases": 0, "oldest_unresolved": None}
PAYMENT_ROWS = {"missing_payment_rows": 0, "companies": 0, "sample_invoice_ids": []}


class Alerts:
  def __init__(self) -> None:
    self.errors: list[dict[str, Any]] = []

  def error(self, event: str, **fields: Any) -> None:
    self.errors.append({"event": event, **fields})

  def info(self, event: str, **fields: Any) -> None:
    return None


class TestCron:
  @pytest.fixture(autouse=True)
  def answers(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, pages: Pages) -> dict[str, Any]:
    """What the checks answer: healthy unless the test says otherwise."""

    @asynccontextmanager
    async def service_session() -> AsyncIterator[AsyncSession]:
      yield session

    answers: dict[str, Any] = {"jobs": HEALTHY, "payment_rows": PAYMENT_ROWS}

    def check(name: str) -> Any:
      async def run(_: AsyncSession) -> dict[str, Any]:
        if isinstance(answers[name], Exception):
          raise answers[name]
        return answers[name]

      return run

    monkeypatch.setattr(jobs, "_service_session", service_session)
    monkeypatch.setattr(import_invariants, "check_sie_import_job_invariants", check("jobs"))
    monkeypatch.setattr(invoices, "check_invoice_payment_row_invariant", check("payment_rows"))
    pages.answers = [_page(done=True)]
    return answers

  async def _run(self) -> tuple[dict[str, Any], Alerts]:
    alerts = Alerts()
    ctx = CronContext(request_id="r", log=alerts, started_at=round(time.time() * 1000))  # type: ignore[arg-type]
    return await jobs.run_invariants.__wrapped__(ctx), alerts  # type: ignore[attr-defined]

  async def _fails(self) -> tuple[jobs.LedgerInvariantError, list[dict[str, Any]]]:
    alerts = Alerts()
    ctx = CronContext(request_id="r", log=alerts, started_at=round(time.time() * 1000))  # type: ignore[arg-type]
    with pytest.raises(jobs.LedgerInvariantError) as raised:
      await jobs.run_invariants.__wrapped__(ctx)  # type: ignore[attr-defined]
    assert all(error["alert"] is True for error in alerts.errors)
    return raised.value, alerts.errors

  async def test_answers_what_a_healthy_ledger_was_checked_for(self, pages: Pages) -> None:
    pages.answers = [_page(done=True, legacy_duplicate_groups=3, legacy_extra_vouchers=4)]
    result, alerts = await self._run()
    # Copies from before imports had a batch are reported, never alerted.
    assert alerts.errors == []
    counts = {"duplicate_groups": 0, "extra_vouchers": 0, "duplicate_samples": [], "legacy_duplicate_groups": 3, "legacy_extra_vouchers": 4}
    assert result == {
      "data": {**counts, **HEALTHY},
      "paymentRows": PAYMENT_ROWS,
      "complete": True,
      "checks": {
        "sie_import_jobs": {"finished": True},
        "sie_import_duplicates": {"finished": True, "companies_checked": 1, "last_company_id": "company-1"},
        "invoice_payment_rows": {"finished": True},
      },
    }

  @pytest.mark.parametrize("count", ["missing_holds", "stale_holds"])
  async def test_fails_on_a_broken_hold(self, answers: dict[str, Any], count: str) -> None:
    answers["jobs"] = {**HEALTHY, count: 1}
    error, [alert] = await self._fails()
    assert (error.status, alert["event"], alert[count]) == (503, "SIE ledger invariant violated", 1)

  async def test_does_not_fail_on_a_paused_job(self, answers: dict[str, Any]) -> None:
    answers["jobs"] = {**HEALTHY, "paused_jobs": 2, "expired_leases": 1}
    result, alerts = await self._run()
    assert (result["complete"], alerts.errors) == (True, [])

  async def test_fails_on_a_missing_payment_row(self, answers: dict[str, Any]) -> None:
    answers["payment_rows"] = {"missing_payment_rows": 2, "companies": 1, "sample_invoice_ids": ["i-1", "i-2"]}
    error, [alert] = await self._fails()
    assert (error.status, alert["event"], alert["missing_payment_rows"]) == (503, "Invoice payment-row invariant violated", 2)

  async def test_fails_on_a_copy_the_import_made_whatever_the_legacy_copies(self, pages: Pages) -> None:
    pages.answers = [_page(done=True, duplicate_groups=1, extra_vouchers=1, duplicate_samples=[{"n": 2}], legacy_duplicate_groups=4861)]
    error, [alert] = await self._fails()
    assert (error.status, alert["event"]) == (503, "SIE ledger invariant violated")
    assert (error.result["data"]["duplicate_samples"], error.result["data"]["legacy_duplicate_groups"]) == ([{"n": 2}], 4861)

  async def test_a_payment_row_check_that_cannot_run_leaves_the_import_checks_standing(self, answers: dict[str, Any]) -> None:
    answers["payment_rows"] = TIMEOUT
    error, _ = await self._fails()
    assert (error.status, error.result["complete"], error.result["paymentRows"]) == (500, False, None)
    assert error.result["checks"]["invoice_payment_rows"] == {"finished": False, "code": "57014"}
    assert error.result["checks"]["sie_import_jobs"] == {"finished": True}
    assert error.result["data"]["stale_holds"] == 0

  async def test_a_check_that_cannot_run_hides_none_of_the_others(self, answers: dict[str, Any], pages: Pages) -> None:
    answers["jobs"] = TIMEOUT
    pages.answers = [_page(), TIMEOUT]
    error, [alert] = await self._fails()
    assert (error.status, error.result["complete"], error.result["paymentRows"]) == (500, False, PAYMENT_ROWS)
    assert error.result["checks"] == {
      "sie_import_jobs": {"finished": False, "code": "57014"},
      "sie_import_duplicates": {"finished": False, "companies_checked": 1, "last_company_id": "company-1", "stopped": "page_failed", "code": "57014"},
      "invoice_payment_rows": {"finished": True},
    }
    # The messages go to the log only.
    message = "canceling statement due to statement timeout"
    assert alert["failures"] == {"sie_import_jobs": message, "sie_import_duplicates": message}
    assert message not in str(error.result)

  async def test_a_violation_outranks_an_incomplete_scan(self, answers: dict[str, Any], pages: Pages) -> None:
    answers["payment_rows"] = TIMEOUT
    pages.answers = [_page(done=True, duplicate_groups=1, extra_vouchers=1)]
    error, alerts = await self._fails()
    assert error.status == 503
    assert [alert["event"] for alert in alerts] == ["SIE ledger invariant violated", "Ledger invariant scan incomplete"]


class TestActors:
  async def test_the_scan_is_scheduled_on_mondays_and_never_retried(self) -> None:
    [trigger] = [trigger for fn, trigger in scheduler_middleware.cron_triggers if fn.__self__.actor_name == "sie.invariants"]
    assert trigger.get_next_fire_time(None, datetime(2026, 11, 15, tzinfo=UTC)) == datetime(2026, 11, 16, 4, 15, tzinfo=UTC)
    assert dramatiq.get_broker().get_actor("sie.invariants").options["max_retries"] == 0

  async def test_a_queued_import_is_worked_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
    worked: list[Any] = []

    async def worker(import_id: str | None = None) -> dict[str, Any]:
      worked.append(import_id)
      return {}

    monkeypatch.setattr(service, "run_sie_worker", worker)
    assert dramatiq.get_broker().get_actor(service.RUN_WORKER_ACTOR).options["max_retries"] == 0
    await jobs.run_import.__wrapped__("import-1")
    assert worked == ["import-1"]

  async def test_the_worker_runs_two_claimers_beside_the_bank_sweeps(self, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    async def worker(import_id: str | None = None) -> dict[str, int]:
      called.append(f"worker {import_id}")
      return {"jobs": 1, "chunks": 3}

    async def sweeps() -> dict[str, int]:
      called.append("sweeps")
      return {"considered": 1, "swept": 1}

    monkeypatch.setattr(service, "run_sie_worker", worker)
    monkeypatch.setattr(service, "run_pending_sie_bank_sweeps", sweeps)
    ctx = CronContext(request_id="r", log=Alerts(), started_at=0)  # type: ignore[arg-type]
    result = await jobs.run_worker.__wrapped__(ctx)  # type: ignore[attr-defined]
    assert result == {"jobs": 2, "chunks": 6, "bankSweeps": {"considered": 1, "swept": 1}}
    assert sorted(called) == ["sweeps", "worker None", "worker None"]

  async def test_the_worker_is_scheduled_every_minute(self) -> None:
    [trigger] = [trigger for fn, trigger in scheduler_middleware.cron_triggers if fn.__self__.actor_name == "sie.worker"]
    assert trigger.get_next_fire_time(None, datetime(2026, 11, 15, 10, 0, 30, tzinfo=UTC)) == datetime(2026, 11, 15, 10, 1, tzinfo=UTC)
    assert dramatiq.get_broker().get_actor("sie.worker").options["max_retries"] == 0
