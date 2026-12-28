"""Ports of src/app/api/invoices/recurring/[id]/run/__tests__/route.test.ts (POST /invoices/recurring/{id}/run, 18 cases)
and recurring/cron/__tests__/route.test.ts (the invoices.recurring actor, 38 cases) over real schedule rows.
As in the TS, executeRecurringSchedule is stood in for: it
answers a real invoice and calls the run's hook as the real one does. The clock is pinned; the run's own sessions are
savepoints on the test's connection. What the TS read off the captured .update payloads and their filters is recorded at
`update_schedule`, the one statement every schedule write goes through. A few cases run the real
execute_recurring_schedule end to end (its own suite is test_recurring_schedule_service.py).
"""

import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog
from api.invoices import jobs as invoice_jobs
from api.invoices import recurring_endpoints, recurring_schedule_claim, recurring_schedule_run, recurring_schedule_service
from api.invoices.recurring_schedule_service import ExecuteResult, RecurringInvoiceKeptError, RecurringRecordNotLandedError, execute_recurring_schedule
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import FakeEmailService, RenderSpy, insert_customer, insert_invoice, upsert_settings
from api.tests.invoicing.test_recurring_routes import insert_schedule, schedule_row
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.asyncio


class Executor:
  """The vi.fn() standing in for executeRecurringSchedule: records each call and performs the run as the real service does
  (runCreates in the TS). The invoice exists, the run's hook records it on the schedule, then the send answers `result`. A
  hook that raises RecurringRecordNotLandedError removes the draft and is re-raised (unless `removal_confirmed` is off);
  anything else keeps it as RecurringInvoiceKeptError. `after_record` stands in for the send; `error` is raised before anything is created."""

  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result: ExecuteResult | None = None
    self.error: Exception | None = None
    self.after_record: Callable[[], None] = lambda: None
    self.removed_drafts: list[str] = []
    self.removal_confirmed = True

  async def __call__(
    self, session: AsyncSession, schedule: dict[str, Any], today: Any = None, *, suppress_auto_send: bool = False, on_invoice_created: Any = None
  ) -> ExecuteResult:
    self.calls.append({"schedule": schedule, "suppress_auto_send": suppress_auto_send})
    if self.error is not None:
      raise self.error
    assert self.result is not None
    try:
      await on_invoice_created(self.result.invoice_id)
    except RecurringRecordNotLandedError as e:
      if not self.removal_confirmed:
        raise RecurringInvoiceKeptError(self.result.invoice_id, e) from e
      self.removed_drafts.append(self.result.invoice_id)
      raise
    except Exception as e:
      raise RecurringInvoiceKeptError(self.result.invoice_id, e) from e
    self.after_record()
    return self.result


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> Executor:
  fake = Executor()
  monkeypatch.setattr(recurring_schedule_service, "execute_recurring_schedule", fake)
  return fake


class Writes:
  """Each UPDATE of the schedule: its fields and its last_run_at gate. `fail[n]` makes the n-th (1 = the claim) answer an
  error without landing, `lost[n]` after it has landed; `miss` lists those that match no row."""

  def __init__(self) -> None:
    self.fields: list[dict[str, Any]] = []
    self.gates: list[Mapping[str, Any] | None] = []
    self.schedules: list[tuple[str, str]] = []
    self.fail: dict[int, str] = {}
    self.lost: dict[int, str] = {}
    self.miss: set[int] = set()


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> Writes:
  spy = Writes()
  real = recurring_schedule_claim.update_schedule

  async def update_schedule(sessions: Any, schedule: Any, fields: Any, *, gate: Any = None) -> bool:
    spy.fields.append(dict(fields))
    spy.gates.append(gate)
    spy.schedules.append((str(schedule["id"]), str(schedule["company_id"])))
    n = len(spy.fields)
    if n in spy.fail:
      raise RuntimeError(spy.fail[n])
    written = False if n in spy.miss else await real(sessions, schedule, fields, gate=gate)
    if n in spy.lost:
      raise RuntimeError(spy.lost[n])
    return written

  monkeypatch.setattr(recurring_schedule_claim, "update_schedule", update_schedule)
  monkeypatch.setattr(recurring_schedule_run, "update_schedule", update_schedule)
  return spy


async def spawned(session: AsyncSession, company: UUID, user: User, number: str = "F-1") -> ExecuteResult:
  invoice_id = await insert_invoice(session, company, user.id, status="draft", invoice_number=number)
  return ExecuteResult(invoice_id=str(invoice_id), invoice_number=number, auto_sent=False, warning=None)


# ── recurring/[id]/run/__tests__/route.test.ts ───────────────────────────────────────────────────────────────────

NOW = datetime(2026, 11, 2, 9, tzinfo=UTC)  # 10:00 in Stockholm, ahead of the schedule's date
LAST_RUN = datetime(2026, 10, 6, 7, tzinfo=UTC)
HELD = "väntar det tills du har gjort något av detta."


def at(value: Any) -> datetime:
  return value if isinstance(value, datetime) else datetime.fromisoformat(value)


class RunNow:
  """A schedule on 6 November, last run 6 October (makeSchedule), and the button."""

  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, executor: Executor, writes: Writes) -> None:
    self.client, self.session, self.company, self.user, self.executor, self.writes = client, session, company, user, executor, writes
    self.id: UUID = UUID(int=1)

  async def schedule(self, **overrides: Any) -> UUID:
    customer = await insert_customer(self.session, self.company, self.user.id)
    values: dict[str, Any] = {
      "day_of_month": 6,
      "interval_months": 1,
      "send_hour": 8,
      "auto_send": False,
      "next_run_date": date(2026, 11, 6),
      "period_start": date(2026, 11, 1),
      "last_run_at": LAST_RUN,
      "generated_count": 2,
      **overrides,
    }
    self.id = await insert_schedule(self.session, self.company, self.user, customer, **values)
    return self.id

  async def creates(self, *, number: str | None = None, auto_sent: bool = False) -> str:
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, status="draft", invoice_number=number)
    self.executor.result = ExecuteResult(invoice_id=str(invoice_id), invoice_number=number, auto_sent=auto_sent, warning=None)
    return str(invoice_id)

  async def click(self) -> httpx.Response:
    return await self.client.post(f"/invoices/recurring/{self.id}/run")


@pytest.fixture
def run_now(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, executor: Executor, writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> RunNow:
  pin(monkeypatch, "2026-11-02T09:00:00")
  return RunNow(client, session, company, user, executor, writes)


class TestRunNow:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID, executor: Executor) -> None:
    assert (await anonymous(app, "POST", f"/invoices/recurring/{UUID(int=1)}/run")).status_code == 401
    assert executor.calls == []

  async def test_returns_404_when_the_schedule_does_not_exist(self, run_now: RunNow) -> None:
    res = await run_now.click()
    assert (res.status_code, res.json()) == (404, {"error": "Schedule not found", "type": "not_found"})
    assert run_now.executor.calls == []

  async def test_generates_an_invoice_records_it_on_the_schedule_and_returns_it(self, run_now: RunNow) -> None:
    s = await run_now.schedule()
    invoice = await run_now.creates(number="F-9")
    res = await run_now.click()
    assert res.status_code == 200
    assert res.json()["data"] == {"invoiceId": invoice, "invoiceNumber": "F-9", "autoSent": False, "warning": None}
    assert len(run_now.executor.calls) == 1
    assert str((await schedule_row(run_now.session, s))["last_invoice_id"]) == invoice


class TestRunNowRecordsBeforeTheSend:
  """accounted#213: run-now recorded its run only after the send, with no claim gate, and a failed record was only logged.
  It now makes the job's run (recurring_schedule_run)."""

  async def test_the_record_is_written_before_the_send_gated_on_this_runs_claim_and_moves_the_period_on(self, run_now: RunNow) -> None:
    s = await run_now.schedule()
    invoice = await run_now.creates()
    at_send: list[dict[str, Any]] = []
    run_now.executor.after_record = lambda: at_send.extend(run_now.writes.fields)
    await run_now.click()
    assert len(at_send) == 2
    assert at_send[1] == {
      # A token of the record's own, not the claim's.
      "last_run_at": datetime(2026, 11, 2, 9, 0, 0, 1000, tzinfo=UTC),
      "last_invoice_id": invoice,
      "last_run_warning": None,
      "generated_count": 3,
      "period_start": "2026-12-01",
    }
    assert run_now.writes.schedules[1] == (str(s), str(run_now.company))
    assert run_now.writes.gates[1] == {"last_run_at": NOW}
    row = await schedule_row(run_now.session, s)
    assert (row["period_start"], row["generated_count"], row["last_run_at"]) == (date(2026, 12, 1), 3, at_send[1]["last_run_at"])

  async def test_ahead_of_the_schedules_date_next_run_date_is_left_alone(self, run_now: RunNow) -> None:
    s = await run_now.schedule()
    await run_now.creates()
    await run_now.click()
    assert "next_run_date" not in run_now.writes.fields[1]
    assert (await schedule_row(run_now.session, s))["next_run_date"] == date(2026, 11, 6)

  async def test_on_or_after_the_schedules_date_next_run_date_moves_to_the_next_date_on_its_own_grid(self, run_now: RunNow) -> None:
    # A quarterly schedule whose 6 October run was held for a person.
    s = await run_now.schedule(next_run_date=date(2026, 10, 6), interval_months=3, period_start=date(2026, 10, 1))
    await run_now.creates()
    await run_now.click()
    row = await schedule_row(run_now.session, s)
    assert (row["next_run_date"], row["period_start"]) == (date(2027, 1, 6), date(2027, 1, 1))

  async def test_on_the_schedules_own_date_the_next_date_is_one_interval_on_never_today(self, run_now: RunNow, monkeypatch: pytest.MonkeyPatch) -> None:
    pin(monkeypatch, "2026-11-06T06:00:00")
    s = await run_now.schedule()
    await run_now.creates()
    await run_now.click()
    assert (await schedule_row(run_now.session, s))["next_run_date"] == date(2026, 12, 6)

  async def test_a_due_date_long_past_moves_one_interval_on_from_that_date_the_jobs_own_rule(self, run_now: RunNow) -> None:
    # Held since 6 September, resolved by hand on 2 November: 6 October has passed too, and is the stale roll's to report.
    s = await run_now.schedule(next_run_date=date(2026, 9, 6), period_start=date(2026, 9, 1))
    await run_now.creates()
    await run_now.click()
    row = await schedule_row(run_now.session, s)
    assert (row["next_run_date"], row["period_start"]) == (date(2026, 10, 6), date(2026, 10, 1))

  async def test_the_sends_warning_is_written_only_while_the_schedule_still_holds_this_runs_record(self, run_now: RunNow) -> None:
    s = await run_now.schedule(auto_send=True)
    await run_now.creates(auto_sent=True)
    await run_now.click()
    # A run that claimed after this record (another tab) has written a held warning this one must not erase.
    assert run_now.writes.schedules[2] == (str(s), str(run_now.company))
    assert run_now.writes.gates[2] == {"last_run_at": run_now.writes.fields[1]["last_run_at"]}

  async def test_loses_its_claim_while_it_creates_its_invoice_its_draft_is_removed_and_it_answers_409(self, run_now: RunNow) -> None:
    await run_now.schedule()
    invoice = await run_now.creates()
    run_now.writes.miss.add(2)  # the record: the claim is another run's now
    res = await run_now.click()
    assert run_now.executor.removed_drafts == [invoice]
    # Not "try again": the other run bills the period, and a retry would bill the next one early.
    assert (res.status_code, res.json()["error"]["code"]) == (409, "RECURRING_RUN_IN_PROGRESS")
    # No hold and no release: the claim is the other run's.
    assert len(run_now.writes.fields) == 2

  async def test_a_failure_after_the_record_without_auto_send_promises_no_note_on_the_schedule(self, run_now: RunNow) -> None:
    await run_now.schedule()
    invoice = await run_now.creates()

    def fails() -> None:
      raise RecurringInvoiceKeptError(invoice, RuntimeError("event bus unavailable"))

    run_now.executor.after_record = fails
    res = await run_now.click()
    assert (res.status_code, res.json()["error"]["code"]) == (500, "RECURRING_RUN_INVOICE_KEPT")
    # The claim and the record, nothing after: the schedule names the invoice and shows no note.
    assert len(run_now.writes.fields) == 2
    assert run_now.writes.fields[1]["last_run_warning"] is None
    assert res.json()["error"]["message"] == (
      "Fakturan kan ha skapats, men körningen kunde inte slutföras. Kontrollera bland fakturorna om den finns innan du försöker igen. "
      + "Visar schemat en anvisning, följ den."
    )

  async def test_an_auto_send_schedule_carries_the_check_that_it_went_out_warning_until_the_send_answers(self, run_now: RunNow) -> None:
    s = await run_now.schedule(auto_send=True)
    await run_now.creates(auto_sent=True)
    await run_now.click()
    assert "utskicket blev inte bekräftat" in run_now.writes.fields[1]["last_run_warning"]
    assert run_now.writes.fields[2] == {"last_run_warning": None}
    assert (await schedule_row(run_now.session, s))["last_run_warning"] is None

  async def test_the_record_answers_an_error_and_the_hold_lands_the_draft_is_removed_and_the_run_given_back_as_it_was_read(self, run_now: RunNow) -> None:
    before = "Körningen 2026-10-06 misslyckades: x. Nytt försök görs automatiskt varje timme idag."
    s = await run_now.schedule(last_run_warning=before)
    invoice = await run_now.creates()
    run_now.writes.fail[2] = "connection refused"
    res = await run_now.click()
    assert res.status_code == 500
    assert run_now.executor.removed_drafts == [invoice]
    hold, release = run_now.writes.fields[2:]
    assert "avbröts: connection refused." in hold["last_run_warning"]
    # Given back only from this run's hold.
    assert run_now.writes.gates[3] == {"last_run_at": hold["last_run_at"]}
    assert (at(release["last_run_at"]), release["last_run_warning"]) == (LAST_RUN, before)
    row = await schedule_row(run_now.session, s)
    assert (row["last_run_at"], row["last_run_warning"]) == (LAST_RUN, before)

  async def test_the_invoice_is_in_place_or_may_be_the_person_is_told_to_check_and_the_schedule_stays_held(self, run_now: RunNow) -> None:
    s = await run_now.schedule()
    # A header insert whose answer was lost and whose read-back failed too.
    run_now.executor.error = RecurringInvoiceKeptError(str(UUID(int=9)), RuntimeError("failed to insert invoice from schedule: reset"))
    res = await run_now.click()
    assert (res.status_code, res.json()["error"]["code"]) == (500, "RECURRING_RUN_INVOICE_KEPT")
    # No release: last_run_at is not handed back.
    assert len(run_now.writes.fields) == 2
    row = await schedule_row(run_now.session, s)
    assert row["last_run_at"] > NOW
    assert "avbröts: failed to insert invoice from schedule: reset" in row["last_run_warning"]
    assert row["last_run_warning"].endswith(HELD)


class TestRunNowOneRunAtATime:
  """accounted#58: "Skapa faktura nu" had no claim, so a second click from another tab, or the hourly job reaching the
  schedule meanwhile, created a second invoice."""

  async def test_409_when_another_run_holds_the_claim_creating_nothing(self, run_now: RunNow) -> None:
    await run_now.schedule()
    run_now.writes.miss.add(1)  # the claim matched no row: last_run_at moved
    res = await run_now.click()
    assert (res.status_code, res.json()["error"]["code"]) == (409, "RECURRING_RUN_IN_PROGRESS")
    assert run_now.executor.calls == []

  async def test_claims_on_the_last_run_at_it_read_writing_the_warning_a_person_reads_if_the_run_never_finishes(self, run_now: RunNow) -> None:
    await run_now.schedule()
    await run_now.creates()
    assert (await run_now.click()).status_code == 200
    gate = run_now.writes.gates[0]
    assert gate is not None and at(gate["last_run_at"]) == LAST_RUN
    claim = run_now.writes.fields[0]
    assert set(claim) == {"last_run_at", "last_run_warning"}
    assert claim["last_run_at"] == NOW
    assert claim["last_run_warning"].startswith("Körningen 2026-11-02 avslutades inte.")
    assert claim["last_run_warning"].endswith(HELD)

  async def test_gives_the_claim_back_when_the_invoice_cannot_be_created_and_answers_the_failure(self, run_now: RunNow) -> None:
    s = await run_now.schedule()
    run_now.executor.error = RuntimeError("customer not found for schedule s-1")
    assert (await run_now.click()).status_code >= 400
    assert len(run_now.writes.fields) == 2
    # The release restores what was read, only while the row still holds this claim.
    assert run_now.writes.gates[1] == {"last_run_at": NOW}
    row = await schedule_row(run_now.session, s)
    assert (row["last_run_at"], row["last_run_warning"]) == (LAST_RUN, None)

  async def test_answers_a_failed_claim_write_as_an_error_and_creates_nothing(self, run_now: RunNow) -> None:
    await run_now.schedule()
    run_now.writes.fail[1] = "connection reset"
    assert (await run_now.click()).status_code >= 500
    assert run_now.executor.calls == []


# ── recurring/cron/__tests__/route.test.ts ───────────────────────────────────────────────────────────────────────


class Sandbox:
  def __init__(self) -> None:
    self.calls: list[Any] = []
    self.value = False
    self.error: Exception | None = None

  async def __call__(self, session: AsyncSession, company_id: Any) -> bool:
    self.calls.append(company_id)
    if self.error is not None:
      raise self.error
    return self.value


@pytest.fixture
def cron(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, executor: Executor) -> Sandbox:
  """The job's sessions are savepoints on the test's connection, the clock is 2026-07-06 08:30 UTC (10:30 in
  Stockholm) unless a case pins another, and the sandbox lookup is recorded."""

  monkeypatch.setattr(
    invoice_jobs, "AsyncSessionMaker", async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
  )
  pin(monkeypatch, "2026-07-06T08:30:00")
  sandbox = Sandbox()
  monkeypatch.setattr(onboarding_service, "is_sandbox_company", sandbox)
  return sandbox


def pin(monkeypatch: pytest.MonkeyPatch, instant: str) -> None:
  now = datetime.fromisoformat(instant).replace(tzinfo=UTC)
  for module in (invoice_jobs, recurring_endpoints, recurring_schedule_run):
    monkeypatch.setattr(module, "now_utc", lambda: now)


async def make_schedule(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> UUID:
  """makeSchedule: due 2026-07-06 on day 6, monthly, send hour 8, never run."""
  customer = await insert_customer(session, company, user.id)
  values: dict[str, Any] = {"day_of_month": 6, "interval_months": 1, "send_hour": 8, "next_run_date": date(2026, 7, 6), "generated_count": 0, **overrides}
  return await insert_schedule(session, company, user, customer, **values)


@pytest.mark.usefixtures("cron")
class TestRecurringCron:
  async def test_sends_a_schedule_due_today_once_the_stockholm_send_hour_has_arrived(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor, cron: Sandbox
  ) -> None:
    await make_schedule(session, company, user, send_hour=8)
    executor.result = await spawned(session, company, user)
    summary = await invoice_jobs.run_recurring_invoices()
    assert len(executor.calls) == 1
    assert summary.succeeded == 1
    assert summary.results[0]["invoiceId"] == executor.result.invoice_id
    # No auto_send on the schedule: no sandbox lookup, no suppression.
    assert cron.calls == []
    assert executor.calls[0]["suppress_auto_send"] is False

  async def test_resolves_the_sandbox_flag_at_the_job_level_and_suppresses_auto_send(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor, cron: Sandbox
  ) -> None:
    await make_schedule(session, company, user, send_hour=8, auto_send=True)
    cron.value = True
    executor.result = await spawned(session, company, user)
    await invoice_jobs.run_recurring_invoices()
    assert [str(c) for c in cron.calls] == [str(company)]
    assert executor.calls[0]["suppress_auto_send"] is True

  async def test_skips_when_a_concurrent_cron_run_already_claimed_the_schedule(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await make_schedule(session, company, user, send_hour=8)
    # The concurrent run claims between this run's read and its compare-and-set.
    real_for_each = invoice_jobs.CronContext.for_each

    async def for_each(self: Any, label: str, items: Any, iteratee: Any) -> Any:
      await session.execute(text("UPDATE recurring_invoice_schedules SET last_run_at = now() WHERE id = :id"), {"id": s})
      return await real_for_each(self, label, items, iteratee)

    monkeypatch.setattr(invoice_jobs.CronContext, "for_each", for_each)
    summary = await invoice_jobs.run_recurring_invoices()
    assert executor.calls == []
    assert summary.results[0]["skipReason"] == "claimed_by_concurrent_run"

  async def test_does_not_send_before_the_chosen_stockholm_hour(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 04:30 UTC = 06:30 Stockholm: hour 6 < send_hour 8.
    pin(monkeypatch, "2026-07-06T04:30:00")
    await make_schedule(session, company, user, send_hour=8)
    summary = await invoice_jobs.run_recurring_invoices()
    assert executor.calls == []
    assert summary.results[0]["skipReason"] == "hour_not_reached"

  async def test_rolls_a_past_due_schedule_forward_without_sending(self, session: AsyncSession, company: UUID, user: User, executor: Executor) -> None:
    await make_schedule(session, company, user, next_run_date=date(2026, 7, 5), day_of_month=5)
    summary = await invoice_jobs.run_recurring_invoices()
    assert executor.calls == []
    assert summary.results[0]["skipReason"] == "stale_rolled_forward"

  async def test_releases_the_claim_and_persists_a_failure_warning_when_execution_throws(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    s = await make_schedule(session, company, user, send_hour=8)
    executor.error = RuntimeError("VAT rate 25% not allowed")
    summary = await invoice_jobs.run_recurring_invoices()
    assert summary.failed == 1
    row = await schedule_row(session, s)
    # The pre-claim last_run_at (null) is back, so a later run retries today, with a user-visible warning.
    assert row["last_run_at"] is None
    assert "2026-07-06 misslyckades" in row["last_run_warning"]
    assert "VAT rate 25% not allowed" in row["last_run_warning"]

  async def test_writes_a_skip_warning_when_rolling_a_stale_schedule_forward(self, session: AsyncSession, company: UUID, user: User) -> None:
    s = await make_schedule(session, company, user, next_run_date=date(2026, 7, 5), day_of_month=5)
    summary = await invoice_jobs.run_recurring_invoices()
    assert summary.results[0]["skipReason"] == "stale_rolled_forward"
    row = await schedule_row(session, s)
    assert row["next_run_date"] == date(2026, 8, 5)
    assert "Ingen faktura skapades den 2026-07-05" in row["last_run_warning"]
    assert "2026-08-05" in row["last_run_warning"]

  async def test_advances_a_quarterly_schedule_one_quarter_after_a_successful_run(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    s = await make_schedule(session, company, user, interval_months=3)
    executor.result = await spawned(session, company, user)
    summary = await invoice_jobs.run_recurring_invoices()
    assert summary.succeeded == 1
    assert (await schedule_row(session, s))["next_run_date"] == date(2026, 10, 6)

  async def test_rolls_a_stale_quarterly_schedule_forward_on_its_own_quarter_grid(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    s = await make_schedule(session, company, user, next_run_date=date(2026, 4, 5), day_of_month=5, interval_months=3)
    summary = await invoice_jobs.run_recurring_invoices()
    assert executor.calls == []
    assert summary.results[0]["skipReason"] == "stale_rolled_forward"
    assert (await schedule_row(session, s))["next_run_date"] == date(2026, 10, 5)

  async def test_skips_a_schedule_that_already_ran_earlier_today(self, session: AsyncSession, company: UUID, user: User, executor: Executor) -> None:
    await make_schedule(session, company, user, last_run_at=datetime(2026, 7, 6, 6, 15, tzinfo=UTC), send_hour=8)
    summary = await invoice_jobs.run_recurring_invoices()
    assert executor.calls == []
    assert summary.results[0]["skipReason"] == "already_ran_today"

  async def test_runs_hourly_at_the_top_of_the_hour_utc_as_a_worker_actor(self) -> None:
    from api.worker import scheduler_middleware

    triggers = [t for f, t in scheduler_middleware.cron_triggers if f.__self__.actor_name == "invoices.recurring"]
    assert len(triggers) == 1
    assert "minute='0'" in str(triggers[0])
    assert "hour='*'" in str(triggers[0])
    assert str(triggers[0].timezone) == "UTC"


class Job:
  """The hourly job on one schedule (makeSchedule) whose run creates one invoice, with every UPDATE of the schedule
  recorded."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, executor: Executor, writes: Writes, sandbox: Sandbox) -> None:
    self.session, self.company, self.user, self.executor, self.writes, self.sandbox = session, company, user, executor, writes, sandbox

  async def schedule(self, **overrides: Any) -> UUID:
    return await make_schedule(self.session, self.company, self.user, **overrides)

  async def creates(self, *, number: str | None = None, auto_sent: bool = False) -> str:
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, status="draft", invoice_number=number)
    self.executor.result = ExecuteResult(invoice_id=str(invoice_id), invoice_number=number, auto_sent=auto_sent, warning=None)
    return str(invoice_id)

  async def run(self) -> invoice_jobs.RecurringRunSummary:
    return await invoice_jobs.run_recurring_invoices()

  async def row(self, schedule_id: UUID) -> dict[str, Any]:
    return dict(await schedule_row(self.session, schedule_id))


@pytest.fixture
def job(session: AsyncSession, company: UUID, user: User, executor: Executor, writes: Writes, cron: Sandbox) -> Job:
  return Job(session, company, user, executor, writes, cron)


CLAIMED_AT = datetime(2026, 7, 6, 8, 30, tzinfo=UTC)
FOR_A_PERSON = (
  'Kontrollera om en faktura skapades för perioden. Om ingen skapades: använd "Skapa faktura nu". '
  + "Om en skapades: se till att schemats periodstart (om den är ifylld) ligger efter fakturans period, och pausa och aktivera sedan schemat. "
  + "Har schemat inte flyttats till nästa körning väntar det tills du har gjort något av detta."
)
HELD_WARNING = f"Körningen 2026-07-05 avbröts: connection reset. {FOR_A_PERSON}"


class TestRecurringCronStaleRoll:
  async def test_the_stale_roll_writes_only_while_the_schedules_last_run_is_the_one_it_read(self, job: Job) -> None:
    last_run = datetime(2026, 6, 5, 6, 30, tzinfo=UTC)
    s = await job.schedule(next_run_date=date(2026, 7, 5), day_of_month=5, last_run_at=last_run)
    await job.run()
    assert job.writes.schedules == [(str(s), str(job.company))]
    gate = job.writes.gates[0]
    assert gate is not None and set(gate) == {"last_run_at"} and at(gate["last_run_at"]) == last_run

  async def test_a_stale_roll_that_finds_the_schedule_moved_on_since_its_read_writes_nothing_over_it(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await job.schedule(next_run_date=date(2026, 7, 5), day_of_month=5)
    real_for_each = invoice_jobs.CronContext.for_each

    async def for_each(self: Any, label: str, items: Any, iteratee: Any) -> Any:
      # A run made by hand records the schedule between this run's read and its roll.
      await job.session.execute(
        text("UPDATE recurring_invoice_schedules SET last_run_at = :at, next_run_date = '2026-08-05', last_run_warning = NULL WHERE id = :id"),
        {"id": s, "at": CLAIMED_AT},
      )
      return await real_for_each(self, label, items, iteratee)

    monkeypatch.setattr(invoice_jobs.CronContext, "for_each", for_each)
    summary = await job.run()
    assert summary.failed == 0
    assert summary.results == [{"scheduleId": str(s), "skipped": True, "skipReason": "claimed_by_concurrent_run"}]
    row = await job.row(s)
    assert (row["last_run_at"], row["last_run_warning"]) == (CLAIMED_AT, None)


class TestRecurringCronRecordsBeforeTheSend:
  async def test_records_the_invoice_on_the_schedule_before_the_send_so_a_run_killed_while_sending_is_not_forgotten(self, job: Job) -> None:
    s = await job.schedule(auto_send=True, period_start=date(2026, 7, 1), generated_count=4)
    invoice = await job.creates(number="F-1", auto_sent=True)
    # What had been written when the send began: a worker killed here writes nothing more.
    at_send: list[dict[str, Any]] = []
    job.executor.after_record = lambda: at_send.extend(job.writes.fields)
    await job.run()
    # [0] is the claim; [1] is the record, complete before a mail is sent.
    assert len(at_send) == 2
    assert at_send[0]["last_run_at"] == CLAIMED_AT
    # Tomorrow's roll cannot claim "Ingen faktura skapades": the schedule is no longer due.
    assert "utskicket blev inte bekräftat" in at_send[1].pop("last_run_warning")
    assert at_send[1] == {
      "next_run_date": "2026-08-06",
      # A token of the record's own, not the claim's: a claim taken from the claim token before the record matches nothing
      # after it (accounted#211).
      "last_run_at": datetime(2026, 7, 6, 8, 30, 0, 1000, tzinfo=UTC),
      "last_invoice_id": invoice,
      "generated_count": 5,
      "period_start": "2026-08-01",
    }
    # Once the send has answered, its outcome replaces the provisional warning.
    assert job.writes.fields[-1] == {"last_run_warning": None}
    row = await job.row(s)
    assert (str(row["last_invoice_id"]), row["next_run_date"], row["last_run_warning"]) == (invoice, date(2026, 8, 6), None)

  async def test_a_draft_only_schedule_carries_no_send_warning_at_any_point(self, job: Job) -> None:
    await job.schedule(auto_send=False)
    invoice = await job.creates()
    await job.run()
    # The claim and the record: nothing to correct afterwards.
    assert len(job.writes.fields) == 2
    assert (job.writes.fields[1]["last_invoice_id"], job.writes.fields[1]["last_run_warning"]) == (invoice, None)

  async def test_the_record_is_gated_on_this_runs_claim(self, job: Job) -> None:
    s = await job.schedule()
    await job.creates()
    await job.run()
    assert job.writes.schedules[1] == (str(s), str(job.company))
    assert job.writes.gates[1] == {"last_run_at": CLAIMED_AT}

  async def test_the_claim_writes_the_warning_a_person_reads_if_the_run_never_finishes(self, job: Job) -> None:
    await job.schedule()
    invoice = await job.creates()
    await job.run()
    # Each case with its own action: an unbilled period is billed with "Skapa faktura nu"; a billed one needs its period
    # start moved first, or the next run bills it again.
    assert job.writes.fields[0] == {"last_run_at": CLAIMED_AT, "last_run_warning": f"Körningen 2026-07-06 avslutades inte. {FOR_A_PERSON}"}
    # The record replaces it once the invoice is on the schedule.
    assert (job.writes.fields[1]["last_invoice_id"], job.writes.fields[1]["last_run_warning"]) == (invoice, None)

  async def test_the_held_warning_names_the_controls_as_the_recurring_invoices_page_labels_them(self, job: Job) -> None:
    await job.schedule()
    await job.creates()
    await job.run()
    # A renamed button would leave the person looking for a control that is not there.
    sv = json.loads((Path(__file__).resolve().parents[6] / "apps/web/src/messages/sv.json").read_text())
    warning = job.writes.fields[0]["last_run_warning"]
    labels = sv["invoice_recurring"]
    assert f'"{labels["run_now"]}"' in warning
    assert f"{labels['pause'].lower()} och {labels['resume'].lower()}" in warning
    assert sv["invoice_recurring_new"]["period_start_label"].lower() in warning

  async def test_a_sandbox_read_that_fails_claims_nothing(self, job: Job) -> None:
    await job.schedule(auto_send=True)
    job.sandbox.error = RuntimeError("connection refused")
    assert (await job.run()).failed == 1
    assert job.executor.calls == []
    # No claim, so no warning that asks a person to step in for a run that created nothing: the next hourly run retries.
    assert job.writes.fields == []


class TestRecurringCronRecordAnswersAnError:
  """It may have landed, or still be on its way."""

  @pytest.fixture
  def sent(self, job: Job) -> list[str]:
    sent: list[str] = []
    job.executor.after_record = lambda: sent.append("sent")
    return sent

  async def test_did_not_land_held_first_then_the_draft_removed_then_the_run_given_back_from_the_hold(self, job: Job, sent: list[str]) -> None:
    s = await job.schedule(auto_send=True, period_start=date(2026, 7, 1))
    invoice = await job.creates(number="F-1", auto_sent=True)
    job.writes.fail[2] = "connection reset"
    assert (await job.run()).failed == 1
    assert sent == []
    assert job.executor.removed_drafts == [invoice]
    _, record, hold, release = job.writes.fields
    # The hold: one UPDATE that moves the claim on and writes the held warning, only while this run holds the claim. Its
    # token is neither the claim's nor the record's.
    assert CLAIMED_AT < record["last_run_at"] < hold["last_run_at"]
    assert hold["last_run_warning"] == f"Körningen 2026-07-06 avbröts: connection reset. {FOR_A_PERSON}"
    assert job.writes.schedules[2] == (str(s), str(job.company))
    assert job.writes.gates[2] == {"last_run_at": CLAIMED_AT}
    # Given back only after the removal, and only from the hold.
    assert release["last_run_at"] is None
    assert f"2026-07-06 misslyckades: schedule update failed for invoice {invoice}: connection reset" in release["last_run_warning"]
    assert job.writes.gates[3] == {"last_run_at": hold["last_run_at"]}
    assert (await job.row(s))["last_run_at"] is None

  async def test_did_not_land_but_the_draft_is_not_confirmed_gone_the_run_is_not_given_back(self, job: Job) -> None:
    s = await job.schedule(period_start=date(2026, 7, 1))
    await job.creates()
    job.writes.fail[2] = "connection reset"
    job.executor.removal_confirmed = False
    assert (await job.run()).failed == 1
    # Claim, record, hold, kept warning: no release, so the hold stays.
    _, record, hold, kept = job.writes.fields
    assert set(kept) == {"last_run_at", "last_run_warning"}
    assert kept["last_run_warning"].endswith(HELD)
    # A token of its own, after every one this run wrote or sent (#206): a write gated on any earlier token, another run's
    # included, matches nothing after it.
    assert CLAIMED_AT < record["last_run_at"] < hold["last_run_at"] < kept["last_run_at"]
    # Written whoever holds the schedule: it only ever holds it.
    assert (job.writes.schedules[3], job.writes.gates[3]) == ((str(s), str(job.company)), None)

  async def test_landed_before_the_hold_the_read_back_finds_this_runs_invoice_and_the_send_goes_on(self, job: Job, sent: list[str]) -> None:
    # The record committed (last_run_at moved off the claim), so the hold matches no row (accounted#211).
    s = await job.schedule(auto_send=True, period_start=date(2026, 7, 1))
    invoice = await job.creates(number="F-1", auto_sent=True)
    job.writes.lost[2] = "connection reset"
    assert (await job.run()).failed == 0
    assert sent == ["sent"]
    assert job.executor.removed_drafts == []
    # No kept warning: the last write is the send's own answer.
    assert job.writes.fields[-1] == {"last_run_warning": None}
    row = await job.row(s)
    assert (str(row["last_invoice_id"]), row["last_run_warning"]) == (invoice, None)

  async def test_not_held_and_the_read_back_does_not_find_it_the_draft_is_kept_and_the_user_told_to_check(self, job: Job, sent: list[str]) -> None:
    await job.schedule(auto_send=True, period_start=date(2026, 7, 1))
    invoice = await job.creates(number="F-1", auto_sent=True)
    job.writes.fail[2] = "connection reset"
    job.writes.miss.add(3)  # the hold matched nothing: another run holds the claim
    assert (await job.run()).failed == 1
    assert sent == []
    # Never removed: the record may still land, and a removal would leave a schedule moved on with no invoice for its period.
    assert job.executor.removed_drafts == []
    kept = job.writes.fields[-1]
    assert set(kept) == {"last_run_at", "last_run_warning"}
    assert f"avbröts: the record of invoice {invoice} on the schedule is not confirmed (moved)" in kept["last_run_warning"]

  async def test_nobody_can_tell_the_draft_is_kept_and_the_claim_held(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await job.schedule()
    await job.creates()
    job.writes.fail |= {2: "connection reset", 3: "connection reset"}

    @asynccontextmanager
    async def refused() -> AsyncIterator[AsyncSession]:
      raise RuntimeError("connection reset")
      yield

    real = recurring_schedule_claim.schedule_records_invoice
    read_backs: list[bool] = []

    async def read_back_fails(_sessions: Any, schedule: Any, invoice_id: str) -> bool:
      read_backs.append(await real(refused, schedule, invoice_id))
      return read_backs[-1]

    monkeypatch.setattr(recurring_schedule_run, "schedule_records_invoice", read_back_fails)
    assert (await job.run()).failed == 1
    assert read_backs == [False]
    assert job.executor.removed_drafts == []
    row = await job.row(s)
    assert row["last_run_at"] >= CLAIMED_AT
    assert row["last_run_warning"].endswith(HELD)

  async def test_the_holds_answer_lost_but_the_read_back_finds_this_runs_invoice_the_run_goes_on(self, job: Job) -> None:
    await job.schedule()
    invoice = await job.creates()
    job.writes.lost[2] = "connection reset"  # the record landed first
    job.writes.fail[3] = "connection reset"  # the hold: not known
    summary = await job.run()
    assert summary.failed == 0
    assert job.executor.removed_drafts == []
    assert summary.results[0]["invoiceId"] == invoice


class TestRecurringCronAfterTheInvoiceExists:
  async def test_a_record_that_finds_the_claim_gone_the_draft_is_removed_and_the_claim_is_not_touched(self, job: Job) -> None:
    await job.schedule()
    invoice = await job.creates()
    job.writes.miss.add(2)
    assert (await job.run()).failed == 1
    assert job.executor.removed_drafts == [invoice]
    # No hold and no release: the claim and the record only, the claim is another run's.
    assert len(job.writes.fields) == 2

  async def test_a_failure_after_the_record_keeps_the_invoice_and_the_records_own_warning(self, job: Job) -> None:
    s = await job.schedule(auto_send=True)
    invoice = await job.creates(number="F-1", auto_sent=True)

    def fails() -> None:
      raise RecurringInvoiceKeptError(invoice, RuntimeError("event bus unavailable"))

    job.executor.after_record = fails
    assert (await job.run()).failed == 1
    assert job.executor.removed_drafts == []
    # The claim and the record, nothing after: no release (no second invoice today), and no held warning. The schedule
    # names the invoice and has moved on; held, its next date would be passed by (accounted#213).
    assert len(job.writes.fields) == 2
    row = await job.row(s)
    assert (str(row["last_invoice_id"]), row["next_run_date"]) == (invoice, date(2026, 8, 6))
    assert "Kontrollera fakturan" in row["last_run_warning"]


class TestRecurringCronHeldForAPerson:
  async def test_a_schedule_held_by_run_now_on_an_earlier_day_is_not_run_on_its_date(self, job: Job) -> None:
    # accounted#213
    s = await job.schedule(last_run_at=datetime(2026, 7, 5, 8, tzinfo=UTC), last_run_warning=f"Körningen 2026-07-05 avslutades inte. {FOR_A_PERSON}")
    assert (await job.run()).results == [{"scheduleId": str(s), "skipped": True, "skipReason": "held_for_a_person"}]
    assert job.executor.calls == []
    assert job.writes.fields == []

  async def test_is_not_rolled_and_gets_no_new_warning(self, job: Job) -> None:
    s = await job.schedule(next_run_date=date(2026, 7, 5), day_of_month=5, last_run_warning=HELD_WARNING)
    assert (await job.run()).results == [{"scheduleId": str(s), "skipped": True, "skipReason": "held_for_a_person"}]
    assert job.writes.fields == []
    assert job.executor.calls == []

  async def _errors(self, monkeypatch: pytest.MonkeyPatch, day: str, hours: Iterable[int]) -> int:
    """How many of the runs at these hours (UTC) of the day said the held schedule as an error."""
    with structlog.testing.capture_logs() as logs:
      for hour in hours:
        pin(monkeypatch, f"{day}T{hour:02}:00:02")
        await invoice_jobs.run_recurring_invoices()
    return len([e for e in logs if e["log_level"] == "error" and "held for a person" in e["event"]])

  async def _held(self, job: Job, **overrides: Any) -> None:
    # Claimed by the 06:00 UTC run (08:00 Stockholm) on 5 July, which never finished.
    values = {"next_run_date": date(2026, 7, 5), "day_of_month": 5, "last_run_at": datetime(2026, 7, 5, 6, 0, 4, tzinfo=UTC), **overrides}
    await job.schedule(last_run_warning=HELD_WARNING, **values)

  async def test_said_once_on_the_day_after_once_on_each_later_day_of_the_week_not_after_it(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    await self._held(job)
    assert await self._errors(monkeypatch, "2026-07-06", range(24)) == 1
    assert await self._errors(monkeypatch, "2026-07-07", [6]) == 1
    assert await self._errors(monkeypatch, "2026-07-12", [6]) == 1  # the 7th day after the missed date
    assert await self._errors(monkeypatch, "2026-07-13", [6]) == 0

  async def test_a_missed_run_costs_that_days_line_not_the_only_one(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    # accounted#211: the 06:00 UTC run on the day after never happens.
    await self._held(job)
    assert await self._errors(monkeypatch, "2026-07-06", [h for h in range(24) if h != 6]) == 0
    assert await self._errors(monkeypatch, "2026-07-07", [6]) == 1

  async def test_a_spring_dst_day_without_the_schedules_stockholm_hour_still_has_the_hour_it_is_said_in(
    self, job: Job, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # accounted#211: Stockholm skips 02:00-03:00 on 29 March 2026. Claimed at 02:00 CET on 28 March (01:00 UTC).
    await self._held(job, next_run_date=date(2026, 3, 28), day_of_month=28, send_hour=2, last_run_at=datetime(2026, 3, 28, 1, 0, 4, tzinfo=UTC))
    assert await self._errors(monkeypatch, "2026-03-29", range(24)) == 1

  async def test_a_stale_schedule_with_any_other_warning_is_rolled_forward_as_before(self, job: Job) -> None:
    await job.schedule(
      next_run_date=date(2026, 7, 5),
      day_of_month=5,
      last_run_warning="Körningen 2026-07-05 misslyckades: x. Nytt försök görs automatiskt varje timme idag.",
    )
    assert (await job.run()).results[0]["skipReason"] == "stale_rolled_forward"


class TestRecurringCronOrderAndBudget:
  async def test_reads_the_due_schedules_in_a_stable_order(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    pin(monkeypatch, "2026-07-06T04:30:00")
    today = [await job.schedule() for _ in range(4)]
    oldest = await job.schedule(next_run_date=date(2026, 7, 4), day_of_month=4)
    # Oldest due date first, then id.
    assert [r["scheduleId"] for r in (await job.run()).results] == [str(oldest), *sorted(str(s) for s in today)]

  async def test_claims_nothing_once_the_time_budget_is_used_up_and_says_how_many_schedules_were_left(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    schedules = [await job.schedule() for _ in range(3)]
    await job.creates()
    elapsed = [0]
    monkeypatch.setattr(invoice_jobs, "_elapsed_ms", lambda _ctx: elapsed[0])
    # The first run takes the job past its budget (200 s of 300 s).
    job.executor.after_record = lambda: elapsed.__setitem__(0, 201_000)
    summary = await job.run()
    assert len(job.executor.calls) == 1
    assert summary.not_reached == 2
    assert [r.get("skipReason") for r in summary.results] == [None, "time_budget_reached", "time_budget_reached"]
    # Not claimed: last_run_at of the other two is untouched, so the next hourly run takes them.
    ran = job.executor.calls[0]["schedule"]["id"]
    assert [(await job.row(s))["last_run_at"] for s in schedules if str(s) != str(ran)] == [None, None]


@pytest.mark.usefixtures("cron")
class TestRecurringCronBillingPeriod:
  async def test_advances_period_start_by_one_interval_after_a_successful_run(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    s = await make_schedule(session, company, user, interval_months=3, period_start=date(2026, 7, 1))
    executor.result = await spawned(session, company, user)
    assert (await invoice_jobs.run_recurring_invoices()).succeeded == 1
    assert (await schedule_row(session, s))["period_start"] == date(2026, 10, 1)

  async def test_records_an_unnumbered_draft_run_so_removing_the_draft_can_give_the_period_back(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    # crm#1285. No auto_send: the draft is created unnumbered (numbered when issued).
    pin(monkeypatch, "2026-10-01T08:30:00")
    s = await job.schedule(day_of_month=1, next_run_date=date(2026, 10, 1), period_start=date(2026, 10, 1))
    invoice = await job.creates()
    assert (await job.run()).succeeded == 1
    row = await job.row(s)
    assert (str(row["last_invoice_id"]), row["period_start"], row["next_run_date"]) == (invoice, date(2026, 11, 1), date(2026, 11, 1))

  async def test_never_writes_period_start_for_a_schedule_without_one(self, session: AsyncSession, company: UUID, user: User, executor: Executor) -> None:
    s = await make_schedule(session, company, user)
    executor.result = await spawned(session, company, user)
    await invoice_jobs.run_recurring_invoices()
    row = await schedule_row(session, s)
    assert (row["period_start"], row["next_run_date"]) == (None, date(2026, 8, 6))

  async def test_leaves_period_start_alone_when_a_stale_schedule_is_rolled_forward(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    s = await make_schedule(session, company, user, next_run_date=date(2026, 7, 5), day_of_month=5, period_start=date(2026, 7, 1))
    await invoice_jobs.run_recurring_invoices()
    assert executor.calls == []
    assert (await schedule_row(session, s))["period_start"] == date(2026, 7, 1)


# ── execute_recurring_schedule end to end ────────────────────────────────────────────────────────────────────────


async def load_schedule(session: AsyncSession, schedule_id: UUID) -> dict[str, Any]:
  from api.invoices.rows import select_one

  row = await select_one(
    session,
    f"SELECT s.*, {recurring_endpoints._ITEMS_JSON} AS items FROM recurring_invoice_schedules s WHERE s.id = CAST(:id AS uuid)",
    {"id": str(schedule_id)},
  )
  assert row is not None
  return row


class TestExecuteRecurringSchedule:
  async def test_spawns_an_unnumbered_draft_with_per_line_vat_and_resolved_placeholders(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await insert_customer(session, company, user.id, customer_type="swedish_business", country="SE")
    s = await insert_schedule(
      session,
      company,
      user,
      customer,
      interval_months=3,
      period_start=date(2026, 7, 1),
      notes="Avser {månad} {år}, {periodstart} - {periodslut}",
      items=[
        {"line_type": "text", "description": "Period {nästa periodstart}", "quantity": 0, "unit": "", "unit_price": 0},
        {"description": "Licens {månad}", "quantity": Decimal("1.5"), "unit": "st", "unit_price": Decimal("333.33"), "vat_rate": 25},
        {"description": "Support", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 12},
      ],
    )
    result = await execute_recurring_schedule(session, await load_schedule(session, s), datetime(2026, 7, 6, 8, 30, tzinfo=UTC))
    assert (result.auto_sent, result.warning) == (False, None)
    assert result.invoice_number is None
    invoice = (await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": UUID(result.invoice_id)})).mappings().one()
    # 1.5 * 333.33 = 499.995, a line net of 500.00 in whole öre; VAT 125.00 and 12.00; vat_rate null for mixed rates.
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"], invoice["vat_rate"]) == (Decimal("600"), Decimal("137"), Decimal("737"), None)
    assert (invoice["invoice_date"], invoice["due_date"], invoice["status"]) == (date(2026, 7, 6), date(2026, 8, 5), "draft")
    assert invoice["notes"] == "Avser juli 2026, 2026-07-01 - 2026-09-30"
    items = (await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :id ORDER BY sort_order"), {"id": invoice["id"]})).mappings().all()
    assert [(i["line_type"], i["description"], i["vat_amount"]) for i in items] == [
      ("text", "Period 2026-10-01", Decimal("0.00")),
      ("product", "Licens juli", Decimal("125.00")),
      ("product", "Support", Decimal("12.00")),
    ]

  async def test_a_company_that_is_not_vat_registered_spawns_a_momsfri_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=False)
    customer = await insert_customer(session, company, user.id, customer_type="swedish_business", country="SE")
    s = await insert_schedule(
      session, company, user, customer, items=[{"description": "Licens", "quantity": 1, "unit": "st", "unit_price": 1000, "vat_rate": 25}]
    )
    result = await execute_recurring_schedule(session, await load_schedule(session, s), datetime(2026, 7, 6, 8, 30, tzinfo=UTC))
    invoice = (await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": UUID(result.invoice_id)})).mappings().one()
    assert (invoice["vat_treatment"], invoice["vat_amount"], invoice["total"], invoice["moms_ruta"]) == ("exempt", Decimal("0.00"), Decimal("1000.00"), None)

  async def test_refuses_a_schedule_with_only_text_rows(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    s = await insert_schedule(session, company, user, customer, items=[{"line_type": "text", "description": "Hej", "quantity": 0, "unit": "", "unit_price": 0}])
    with pytest.raises(RuntimeError, match="has no billable items"):
      await execute_recurring_schedule(session, await load_schedule(session, s))

  async def test_suppressed_auto_send_keeps_the_draft_with_the_manual_send_warning(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    customer = await insert_customer(session, company, user.id, email="kund@test.se")
    s = await insert_schedule(session, company, user, customer, auto_send=True)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), suppress_auto_send=True)
    assert (result.auto_sent, result.warning) == (False, recurring_schedule_service.MANUAL_SEND_WARNING)


class TestExecuteRecurringScheduleAutoSend:
  """The real auto-send: render, issue and book, then the tracked email through invoice_deliveries' RPC ports."""

  @pytest.fixture(autouse=True)
  def _sendable(self, monkeypatch: pytest.MonkeyPatch, render_spy: RenderSpy) -> None:
    render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"

    async def entitled(*_args: Any) -> bool:
      return True

    monkeypatch.setattr(recurring_schedule_service.capabilities, "has_capability", entitled)

  async def _schedule(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    await upsert_settings(
      session,
      company,
      user.id,
      company_name="Test Firma",
      accounting_method="accrual",
      entity_type="enskild_firma",
      bankgiro="123-4567",
      vat_registered=True,
      vat_number="SE556012579001",
      address_line1="Testgatan 1",
      postal_code="111 22",
      city="Stockholm",
    )
    await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
    address = {"address_line1": "Kundgatan 2", "postal_code": "222 33", "city": "Lund"}
    customer = await insert_customer(session, company, user.id, "Kund AB", email="kund@test.se", customer_type="swedish_business", country="SE", **address)
    return await insert_schedule(
      session, company, user, customer, auto_send=True, items=[{"description": "Konsult", "quantity": 10, "unit": "tim", "unit_price": 1000, "vat_rate": 25}]
    )

  async def _delivery(self, session: AsyncSession, invoice_id: str) -> dict[str, Any]:
    return dict((await session.execute(text("SELECT * FROM invoice_deliveries WHERE invoice_id = :i"), {"i": UUID(invoice_id)})).mappings().one())

  async def test_issues_books_and_emails_the_invoice_with_its_delivery_recorded(
    self, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
  ) -> None:
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), datetime(2024, 6, 15, 8, 30, tzinfo=UTC))
    assert (result.auto_sent, result.warning) == (True, None)
    invoice = (await session.execute(text("SELECT status, journal_entry_id FROM invoices WHERE id = :i"), {"i": UUID(result.invoice_id)})).one()
    assert invoice.status == "sent"
    assert invoice.journal_entry_id is not None
    delivery = await self._delivery(session, result.invoice_id)
    assert (delivery["status"], delivery["to_addresses"], delivery["provider_message_id"]) == ("sent", ["kund@test.se"], "msg-1")
    linked = await session.scalar(text("SELECT journal_entry_id FROM document_attachments WHERE id = :d"), {"d": delivery["document_attachment_id"]})
    assert linked == invoice.journal_entry_id
    assert len(email_service.sent) == 1
    assert email_service.sent[0].attachments[0].content == b"%PDF-1.4\n%fake-pdf\n"

  async def test_a_provider_failure_after_booking_leaves_the_invoice_issued_with_a_manual_delivery_warning(
    self, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
  ) -> None:
    from api.mailer.service import SendEmailResult

    email_service.result = SendEmailResult(success=False, provider="resend", error="boom")
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), datetime(2024, 6, 15, 8, 30, tzinfo=UTC))
    assert result.auto_sent is False
    assert result.warning is not None
    assert "är utfärdad och bokförd men e-postmeddelandet kunde inte skickas" in result.warning
    delivery = await self._delivery(session, result.invoice_id)
    assert (delivery["status"], delivery["document_attachment_id"], delivery["error_code"]) == ("failed", None, "provider_failed")
    status = await session.scalar(text("SELECT status FROM invoices WHERE id = :i"), {"i": UUID(result.invoice_id)})
    assert status == "sent"
