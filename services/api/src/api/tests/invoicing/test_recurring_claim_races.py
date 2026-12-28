"""Port of src/app/api/invoices/recurring/cron/__tests__/route-claim-races.test.ts (31 cases): the recurring job and "Skapa
faktura nu" on one schedule, with the real run and the real service between them, never bill a period twice and never
leave one unbilled with nobody told (accounted#211, #213, #206). TestTheJobCutShort* is route-held-runs.test.ts (11 cases): the
job cut at each step, then run again later the same day and on the two days after.

The TS kept one schedule and its invoices in memory and applied each statement as Postgres would. Here they are rows of a
database of this module's own, the job, the clicks and the edits commit for real on connections of their own, and a test
cuts a statement where the port sends it: every UPDATE of the schedule goes through `update_schedule`, and the header
insert, its read-back, the lines and the draft's removal through one function each. A cut fails without landing (the
database is down) or lands with its answer lost. Only the far end of the send (number, PDF, booking, mail) is stood in for,
as in the TS. Each invoice names the period it bills: the schedule's notes are "{periodstart}".
"""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth.dependencies import verify_token
from api.common.db.postgres import create_async_engine
from api.common.route_context import request_user
from api.invoices import jobs as invoice_jobs
from api.invoices import recurring_endpoints, recurring_schedule_claim, recurring_schedule_run
from api.invoices import recurring_schedule_service as service
from api.invoices.issue_and_book import IssueResult
from api.onboarding import service as onboarding_service
from api.postgres import get_db_session
from api.tests.fixtures.base import TEST_USER_INFO, _fake_verify_token
from api.tests.fixtures.scratch import scratch_database
from api.tests.invoicing.conftest import insert_customer, upsert_settings
from api.tests.invoicing.test_recurring_routes import insert_schedule
from api.tests.tenancy.conftest import make_company
from api.users.service import user_service
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.asyncio

HELD = "Har schemat inte flyttats till nästa körning väntar det tills du har gjort något av detta."

# What happens to a statement: it lands, fails without landing ('down'), is refused by the database itself ('refused'), or
# lands with its answer lost ('lost'), answered as a connection lost at COMMIT ('pgrst001') or as a duplicate of its own
# key ('dup').
type Fate = Literal["lands", "down", "lost", "refused", "pgrst001", "dup"]
type Hook = Callable[[], Awaitable[None]]


def pg_error(code: str, message: str) -> DBAPIError:
  return DBAPIError("INSERT", {}, SimpleNamespace(sqlstate=code, message=message))  # type: ignore[arg-type]


def failure(fate: Fate) -> Exception:
  match fate:
    case "down":
      return RuntimeError("connection refused")
    case "refused":
      return pg_error("40P01", "deadlock detected")
    case "pgrst001":
      return pg_error("08006", "Database client error. Retrying the connection.")
    case "dup":
      return pg_error("23505", 'duplicate key value violates unique constraint "invoices_pkey"')
  return RuntimeError("upstream connect error or disconnect/reset before headers")


class Races:
  """The schedule in its database, the cuts, and the two doors."""

  def __init__(self, engine: AsyncEngine, client: httpx.AsyncClient, schedule_id: UUID, company_id: UUID) -> None:
    self.maker = async_sessionmaker(engine, expire_on_commit=False)
    self.client = client
    self.id = schedule_id
    self.company_id = company_id
    self.now = datetime(2026, 7, 6, 8, 30, tzinfo=UTC)
    # Invoices mailed to the customer, by id.
    self.sent: list[str] = []
    # What happens to a statement, by `<kind>#<n>`: update#2 is the second UPDATE of the schedule.
    self.fates: dict[str, Fate] = {}
    self.counts: Counter[str] = Counter()
    # Run right after the n-th UPDATE of the schedule has applied.
    self.after_update: dict[int, Hook] = {}
    # Run while the n-th invoice INSERT is on its way, before it applies.
    self.during_insert: dict[int, Hook] = {}
    # What run-now's next read of its schedule returns: a read taken earlier.
    self.run_now_sees: dict[str, Any] | None = None
    # The worker is killed right after this step: nothing after it lands.
    self.kill_after: Literal["insert", "delete", "send"] | None = None
    self.kill_after_update = 0
    self.killed = False
    # Run once the job has read the due schedules.
    self.during_due_read: Hook | None = None
    # Run while the mail is on its way, before it is sent.
    self.during_send: Hook | None = None
    # The n-th insert of invoice lines never answers (the worker is frozen, then killed); `frozen` is set.
    self.freeze_lines_insert = 0
    self.frozen = asyncio.Event()
    self.clicks: list[asyncio.Task[httpx.Response]] = []

  def fate(self, kind: str) -> Fate:
    self.counts[kind] += 1
    return "down" if self.killed else self.fates.get(f"{kind}#{self.counts[kind]}", "lands")

  async def step[T](self, kind: str, run: Callable[[], Awaitable[T]]) -> T:
    fate = self.fate(kind)
    if fate in ("down", "refused"):
      raise failure(fate)
    answer = await run()
    if fate != "lands":
      raise failure(fate)
    return answer

  # The doors.

  async def job_at(self, instant: str) -> invoice_jobs.RecurringRunSummary:
    self.now = datetime.fromisoformat(instant)
    return await invoice_jobs.run_recurring_invoices()

  async def run_now_at(self, instant: str) -> httpx.Response:
    self.now = datetime.fromisoformat(instant)
    return await self.client.post(f"/invoices/recurring/{self.id}/run")

  async def run_now(self) -> httpx.Response:
    """The button, a second after whatever ran before it: the clock moves on between two requests."""
    return await self.run_now_at((self.now + timedelta(seconds=1)).isoformat())

  def click(self) -> asyncio.Task[httpx.Response]:
    """The button from another tab, while this one goes on."""
    self.clicks.append(asyncio.create_task(self.run_now()))
    return self.clicks[-1]

  async def edit(self, body: dict[str, Any], instant: str) -> httpx.Response:
    self.now = datetime.fromisoformat(instant)
    return await self.client.patch(f"/invoices/recurring/{self.id}", json=body)

  async def carry_on(self) -> tuple[list[Any], list[Any], list[Any]]:
    """The job later the same day, the next day and the day after, with the database up: each run's results."""
    self.fates.clear()
    self.kill_after = None
    self.kill_after_update = 0
    self.killed = False
    return (
      (await self.job_at("2026-07-06T11:30:00+00:00")).results,
      (await self.job_at("2026-07-07T08:30:00+00:00")).results,
      (await self.job_at("2026-07-08T08:30:00+00:00")).results,
    )

  # What is in the database.

  async def row(self) -> dict[str, Any]:
    async with self.maker() as session:
      return dict((await session.execute(text("SELECT * FROM recurring_invoice_schedules WHERE id = :id"), {"id": self.id})).mappings().one())

  async def set(self, **columns: Any) -> None:
    async with self.maker() as session:
      await session.execute(
        text(f"UPDATE recurring_invoice_schedules SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :id"), {"id": self.id, **columns}
      )
      await session.commit()

  async def _invoices(self, column: str) -> list[str]:
    async with self.maker() as session:
      return sorted(str(v) for v in (await session.execute(text(f"SELECT {column} FROM invoices WHERE company_id = :c"), {"c": self.company_id})).scalars())

  async def periods(self) -> list[str]:
    """The periods the invoices that exist bill, one entry per invoice."""
    return await self._invoices("notes")

  async def invoice_ids(self) -> list[str]:
    return await self._invoices("id")

  async def says(self) -> str:
    return (await self.row())["last_run_warning"] or ""

  async def dates(self) -> tuple[str, str]:
    row = await self.row()
    return str(row["next_run_date"]), str(row["period_start"])

  async def expect_held(self) -> None:
    """A schedule that may have an invoice it does not record waits for a person: no run bills it again."""
    assert await self.dates() == ("2026-07-06", "2026-07-01")
    assert (await self.says()).endswith(HELD)

  async def person_acts(self, instant: str) -> None:
    """A person who reads "Ingen faktura skapades" on the schedule bills it by hand."""
    if "Ingen faktura skapades" in await self.says():
      await self.run_now_at(instant)


def skips(results: list[dict[str, Any]]) -> list[str | None]:
  return [r.get("skipReason") for r in results]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "recurring_races") as url:
    yield url


@pytest_asyncio.fixture
async def races(scratch_url: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Races]:
  from api.app import app

  engine = create_async_engine(dsn=scratch_url, application_name="test_recurring_claim_races", pool_size=8, pool_recycle=-1)
  maker = async_sessionmaker(engine, expire_on_commit=False)
  async with maker() as session:
    await session.execute(text("DELETE FROM recurring_invoice_schedules"))
    user = await user_service.get_or_create_by_sub(session, TEST_USER_INFO.sub, TEST_USER_INFO.email)
    company = await make_company(session, user)
    await upsert_settings(session, company, user.id, company_name="Exempelbolaget AB", bankgiro="123-4567", vat_registered=True)
    customer = await insert_customer(session, company, user.id, email="kund@test.se", customer_type="swedish_business", country="SE")
    schedule = await insert_schedule(
      session,
      company,
      user,
      customer,
      items=[{"line_type": "product", "description": "Förvaltning", "quantity": 1, "unit": "st", "unit_price": 1000, "vat_rate": 25}],
      name="Förvaltning",
      day_of_month=6,
      interval_months=1,
      send_hour=8,
      payment_terms_days=30,
      notes="{periodstart}",
      auto_send=False,
      next_run_date=date(2026, 7, 6),
      period_start=date(2026, 7, 1),
      last_run_at=datetime(2026, 6, 6, 6, 30, tzinfo=UTC),
      generated_count=4,
    )
    await session.commit()

  async def request_session() -> AsyncIterator[AsyncSession]:
    async with maker() as session:
      yield session
      await session.commit()

  overrides = {get_db_session: request_session, verify_token: _fake_verify_token, request_user: _fake_verify_token}
  app.dependency_overrides.update(overrides)  # type: ignore[arg-type]
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
    r = Races(engine, client, schedule, company)
    install(monkeypatch, r)
    yield r
    for click in r.clicks:
      click.cancel()
    await asyncio.gather(*r.clicks, return_exceptions=True)
  for dependency in overrides:
    app.dependency_overrides.pop(dependency)
  await engine.dispose()


def install(monkeypatch: pytest.MonkeyPatch, r: Races) -> None:
  for module in (invoice_jobs, recurring_endpoints, recurring_schedule_run):
    monkeypatch.setattr(module, "now_utc", lambda: r.now)
  monkeypatch.setattr(invoice_jobs, "AsyncSessionMaker", r.maker)

  real_for_each = invoice_jobs.CronContext.for_each

  async def for_each(self: Any, label: str, items: Any, iteratee: Any) -> Any:
    during, r.during_due_read = r.during_due_read, None
    if during is not None:
      await during()
    return await real_for_each(self, label, items, iteratee)

  monkeypatch.setattr(invoice_jobs.CronContext, "for_each", for_each)

  real_maybe = recurring_endpoints._maybe

  async def maybe(session: AsyncSession, sql: str, values: dict[str, Any]) -> dict[str, Any] | None:
    seen, r.run_now_sees = r.run_now_sees, None
    return seen if seen is not None else await real_maybe(session, sql, values)

  monkeypatch.setattr(recurring_endpoints, "_maybe", maybe)

  real_update = recurring_schedule_claim.update_schedule

  async def update_schedule(*args: Any, **kwargs: Any) -> bool:
    async def run() -> bool:
      n = r.counts["update"]
      written = await real_update(*args, **kwargs)
      if n in r.after_update:
        await r.after_update[n]()
      if n == r.kill_after_update:
        r.killed = True
      return written

    return await r.step("update", run)

  monkeypatch.setattr(recurring_schedule_claim, "update_schedule", update_schedule)
  monkeypatch.setattr(recurring_schedule_run, "update_schedule", update_schedule)

  real_records = recurring_schedule_claim.schedule_records_invoice

  async def schedule_records_invoice(*args: Any) -> bool:
    return False if r.fate("read") != "lands" else await real_records(*args)

  monkeypatch.setattr(recurring_schedule_run, "schedule_records_invoice", schedule_records_invoice)

  real_header = service._insert_header

  async def insert_header(session: AsyncSession, durable: bool, values: dict[str, Any]) -> None:
    n = r.counts["insert"] + 1
    if n in r.during_insert and not r.killed:
      hook = r.during_insert[n]
      # The hook's own click inserts too: count this statement first.
      r.counts["insert"] = n
      await hook()
      fate = r.fates.get(f"insert#{n}", "lands")
      assert fate == "lands"
      await real_header(session, durable, values)
    else:
      await r.step("insert", lambda: real_header(session, durable, values))
    if r.kill_after == "insert":
      r.killed = True

  monkeypatch.setattr(service, "_insert_header", insert_header)

  for kind, name in (("readback", "_read_back_header"), ("delete", "_delete_unnumbered_draft")):

    def cut(kind: str, real: Any) -> Any:
      async def run(*args: Any) -> Any:
        answer = await r.step(kind, lambda: real(*args))
        if kind == r.kill_after:
          r.killed = True
        return answer

      return run

    monkeypatch.setattr(service, name, cut(kind, getattr(service, name)))

  real_lines = service._insert_lines

  async def insert_lines(*args: Any) -> None:
    async def run() -> None:
      if r.counts["lines"] == r.freeze_lines_insert:
        r.frozen.set()
        await asyncio.Event().wait()
      await real_lines(*args)

    await r.step("lines", run)

  monkeypatch.setattr(service, "_insert_lines", insert_lines)

  # The far end of the send: what it would do to the invoice, and the mail.
  async def set_invoice(session: AsyncSession, invoice: dict[str, Any], **columns: Any) -> None:
    await session.execute(text(f"UPDATE invoices SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :id"), {"id": UUID(str(invoice["id"])), **columns})

  async def ensure_invoice_number(session: AsyncSession, _company_id: Any, invoice: dict[str, Any]) -> str:
    invoice["invoice_number"] = f"F-{invoice['id']}"
    await set_invoice(session, invoice, invoice_number=invoice["invoice_number"])
    return invoice["invoice_number"]

  async def mark_invoice_sent_and_book(session: AsyncSession, *, invoice: dict[str, Any], **_kwargs: Any) -> IssueResult:
    await set_invoice(session, invoice, status="sent")
    return IssueResult(ok=True, journal_entry_id="je-1")

  async def send_tracked_invoice_email(_session: AsyncSession, *, invoice_id: str, **_kwargs: Any) -> Any:
    during, r.during_send = r.during_send, None
    if during is not None:
      await during()
    r.sent.append(invoice_id)
    if r.kill_after == "send":
      r.killed = True
    return SimpleNamespace(success=True, delivery_id="delivery-1", document_id="document-1", tracking_warning=None, error=None)

  def answers(value: Any) -> Any:
    async def answer(*_args: Any, **_kwargs: Any) -> Any:
      return value

    return answer

  monkeypatch.setattr(service.mailer_service, "get_email_service", lambda: SimpleNamespace(is_configured=lambda: True))
  monkeypatch.setattr(service.capabilities, "has_capability", answers(True))
  monkeypatch.setattr(onboarding_service, "is_sandbox_company", answers(False))
  monkeypatch.setattr(service, "ensure_invoice_number", ensure_invoice_number)
  monkeypatch.setattr(service, "issuable", lambda *_args: None)
  monkeypatch.setattr(service, "mark_invoice_sent_and_book", mark_invoice_sent_and_book)
  monkeypatch.setattr(service, "send_tracked_invoice_email", send_tracked_invoice_email)
  for name, value in {
    "resolve_invoice_sender": None,
    "apply_payment_link_to_invoice": {"failure": None},
    "render_invoice_pdf_buffer": SimpleNamespace(buffer=b"pdf"),
    "restore_unbooked_draft": True,
    "archive_issued_invoice_pdf": None,
    "reserve_invoice_delivery": "delivery-1",
  }.items():
    monkeypatch.setattr(service, name, answers(value))
  monkeypatch.setattr(service.document_service, "link_to_journal_entry", answers(None))


JOB = "2026-07-06T08:30:00+00:00"
DAY_BEFORE = "2026-07-05T08:00:00+00:00"
JULY, AUGUST, SEPTEMBER = "2026-07-01", "2026-08-01", "2026-09-01"


async def expect_moved_on(races: Races) -> None:
  row = await races.row()
  assert (str(row["next_run_date"]), str(row["period_start"]), row["generated_count"], row["last_run_warning"]) == ("2026-08-06", AUGUST, 5, None)


class TestTheJobAndTheButtonOnOneSchedule:
  """accounted#211."""

  async def test_as_a_control_a_run_that_goes_through_bills_the_period_once_and_moves_the_schedule_on(self, races: Races) -> None:
    await races.job_at(JOB)
    later, next_day, _ = await races.carry_on()
    assert await races.periods() == [JULY]
    await expect_moved_on(races)
    # Moved on to August: not due again this month.
    assert (later, next_day) == ([], [])


class TestTheButtonRacingTheJobsRun:
  async def test_read_while_the_job_held_the_schedule_claimed_after_its_record_409_and_the_period_is_billed_once(self, races: Races) -> None:
    # The page read the schedule, or the click arrived, right after the job's claim.
    async def read() -> None:
      async with races.maker() as session:
        where = {"id": str(races.id), "c": str(races.company_id)}
        races.run_now_sees = await recurring_endpoints.select_one(
          session,
          f"SELECT s.*, {recurring_endpoints._ITEMS_JSON} AS items FROM recurring_invoice_schedules s WHERE {recurring_endpoints._BY_ID}",
          where,
        )

    races.after_update[1] = read
    await races.job_at(JOB)
    res = await races.run_now()
    assert await races.periods() == [JULY]
    assert res.status_code == 409
    assert await races.dates() == ("2026-08-06", AUGUST)
    assert (await races.row())["generated_count"] == 5
    await races.carry_on()
    assert await races.periods() == [JULY]

  async def test_claimed_while_the_job_creates_its_invoice_the_jobs_record_finds_its_claim_gone_and_removes_its_draft(self, races: Races) -> None:
    answers: list[httpx.Response] = []

    async def click() -> None:
      answers.append(await races.run_now())

    races.during_insert[1] = click
    first = await races.job_at(JOB)
    assert answers[0].status_code == 200
    assert first.failed == 1
    assert await races.periods() == [JULY]
    await races.carry_on()
    assert await races.periods() == [JULY]

  async def test_after_the_job_has_finished_the_button_bills_the_next_period_not_the_same_one_again(self, races: Races) -> None:
    await races.job_at(JOB)
    assert (await races.run_now()).status_code == 200
    assert await races.periods() == [JULY, AUGUST]


class TestTheHeaderInsertAnswersAnError:
  async def test_it_landed_the_run_reads_it_back_by_the_id_it_gave_it_and_goes_on(self, races: Races) -> None:
    races.fates["insert#1"] = "lost"
    await races.job_at(JOB)
    later, next_day, _ = await races.carry_on()
    assert await races.periods() == [JULY]
    await expect_moved_on(races)
    assert (later, next_day) == ([], [])

  async def test_it_landed_and_its_read_back_fails_too_the_draft_is_kept_and_the_schedule_waits_for_a_person(self, races: Races) -> None:
    races.fates |= {"insert#1": "lost", "readback#1": "down"}
    await races.job_at(JOB)
    later, next_day, day_after = await races.carry_on()
    assert await races.periods() == [JULY]
    await races.expect_held()
    assert (skips(later), skips(next_day), skips(day_after)) == (["already_ran_today"], ["held_for_a_person"], ["held_for_a_person"])

  async def test_it_never_landed_the_schedule_waits_for_a_person_and_the_button_then_bills_the_period_once(self, races: Races) -> None:
    races.fates["insert#1"] = "down"
    await races.job_at(JOB)
    await races.carry_on()
    # Nobody can tell this from the case above, so it is not billed behind a person's back.
    assert await races.periods() == []
    await races.expect_held()
    # What the held warning says to do when no invoice was created.
    assert (await races.run_now()).status_code == 200
    assert await races.periods() == [JULY]


class TestTheRecordAnswersAnErrorOnAScheduleThatSends:
  @pytest_asyncio.fixture(autouse=True)
  async def _sends(self, races: Races) -> None:
    await races.set(auto_send=True)

  async def test_it_landed_the_read_back_finds_this_runs_invoice_and_the_send_goes_on_billed_and_sent_once(self, races: Races) -> None:
    races.fates["update#2"] = "lost"  # the record
    await races.job_at(JOB)
    await races.carry_on()
    assert await races.periods() == [JULY]
    assert races.sent == await races.invoice_ids()
    await expect_moved_on(races)

  async def test_it_landed_and_the_read_back_fails_too_the_invoice_is_kept_unsent_and_the_person_is_told(self, races: Races) -> None:
    races.fates |= {"update#2": "lost", "read#1": "down"}  # the record, the read-back
    await races.job_at(JOB)
    await races.carry_on()
    assert await races.periods() == [JULY]
    assert races.sent == []
    assert await races.dates() == ("2026-08-06", AUGUST)
    assert "Kontrollera om en faktura skapades för perioden" in await races.says()

  async def test_it_never_landed_held_the_draft_removed_the_run_given_back_the_next_hour_bills_and_sends_once(self, races: Races) -> None:
    races.fates["update#2"] = "down"  # the record
    await races.job_at(JOB)
    assert await races.periods() == []
    later, _, _ = await races.carry_on()
    assert len([r["invoiceId"] for r in later]) == 1
    assert await races.periods() == [JULY]
    assert races.sent == await races.invoice_ids()


# ── accounted#213: "Skapa faktura nu" records its run as the hourly run does ─────────────────────────────────────


class TestTheRunMadeByHandIsRecordedBeforeItsSend:
  @pytest_asyncio.fixture(autouse=True)
  async def _sends(self, races: Races) -> None:
    await races.set(auto_send=True)

  async def test_the_record_answers_an_error_once_the_invoice_exists_the_person_is_not_told_it_was_created(self, races: Races) -> None:
    races.fates["update#2"] = "down"  # after the claim, the schedule's next write
    res = await races.run_now_at(DAY_BEFORE)
    await races.carry_on()
    assert await races.periods() == [JULY]
    assert len(races.sent) == 1
    assert res.status_code != 200

  async def test_killed_between_the_send_and_the_record_the_hourly_run_does_not_bill_the_period_again(self, races: Races) -> None:
    races.kill_after = "send"
    await races.run_now_at(DAY_BEFORE)
    await races.carry_on()
    # Clicked ahead of the date: July by hand, August by the hourly run on its date.
    assert await races.periods() == [JULY, AUGUST]
    assert sorted(races.sent) == await races.invoice_ids()

  async def test_killed_once_its_invoice_exists_before_the_record_the_schedule_waits_for_a_person(self, races: Races) -> None:
    races.kill_after = "insert"
    await races.run_now_at(DAY_BEFORE)
    later, next_day, _ = await races.carry_on()
    assert await races.periods() == [JULY]
    await races.expect_held()
    assert (skips(later), skips(next_day)) == (["held_for_a_person"], ["held_for_a_person"])


class TestTheHeaderInsertByHandLandsButItsAnswerIsLost:
  @pytest_asyncio.fixture(autouse=True)
  async def _sends(self, races: Races) -> None:
    await races.set(auto_send=True)

  async def test_the_run_goes_on_with_the_invoice_it_finds_by_its_id_so_the_person_has_no_reason_to_click_again(self, races: Races) -> None:
    races.fates["insert#1"] = "lost"
    first = await races.run_now_at(DAY_BEFORE)
    # A person clicks again only when told it failed.
    if not first.is_success:
      await races.run_now()
    assert first.status_code == 200
    assert await races.periods() == [JULY]
    assert races.sent == await races.invoice_ids()
    row = await races.row()
    assert (str(row["period_start"]), str(row["last_invoice_id"]), row["generated_count"]) == (AUGUST, races.sent[0], 5)

  async def test_nobody_can_tell_whether_it_landed_the_person_is_told_to_check_the_drafts(self, races: Races) -> None:
    races.fates |= {"insert#1": "lost", "readback#1": "down"}
    first = await races.run_now_at(DAY_BEFORE)
    later, next_day, _ = await races.carry_on()
    assert first.json()["error"]["code"] == "RECURRING_RUN_INVOICE_KEPT"
    assert await races.periods() == [JULY]
    assert races.sent == []
    await races.expect_held()
    assert (skips(later), skips(next_day)) == (["held_for_a_person"], ["held_for_a_person"])


class TestTheRunMadeByHandIsTheOneThatWasDue:
  async def test_on_a_held_schedule_the_next_hourly_run_says_nothing_false_and_nothing_bills_the_next_period_early(self, races: Races) -> None:
    races.fates["insert#1"] = "down"  # the hourly run cannot tell whether its invoice landed
    await races.job_at(JOB)
    await races.expect_held()
    races.fates.clear()
    # The day after, a person finds no invoice for July and does what the schedule says.
    res = await races.run_now_at("2026-07-07T07:00:00+00:00")
    await races.job_at("2026-07-07T08:30:00+00:00")
    await races.person_acts("2026-07-07T09:00:00+00:00")
    assert res.status_code == 200
    assert "Ingen faktura skapades" not in await races.says()
    assert await races.periods() == [JULY]
    assert await races.dates() == ("2026-08-06", AUGUST)
    # August is billed on its own date, once.
    await races.job_at("2026-08-06T08:30:00+00:00")
    assert await races.periods() == [JULY, AUGUST]

  async def test_on_its_own_day_before_its_hour_the_day_after_says_nothing_false(self, races: Races) -> None:
    # 07:00 in Stockholm; the schedule's hour is 08.
    await races.run_now_at("2026-07-06T05:00:00+00:00")
    await races.carry_on()
    await races.person_acts("2026-07-08T09:00:00+00:00")
    assert "Ingen faktura skapades" not in await races.says()
    assert await races.periods() == [JULY]
    assert await races.dates() == ("2026-08-06", AUGUST)

  async def test_ahead_of_its_date_the_cadence_stays_and_the_hourly_run_bills_the_next_period_on_the_date(self, races: Races) -> None:
    await races.run_now_at("2026-07-01T08:00:00+00:00")
    assert await races.dates() == ("2026-07-06", AUGUST)
    await races.job_at(JOB)
    assert await races.periods() == [JULY, AUGUST]


class TestAnInsertTheDatabaseItselfRefused:
  async def test_nothing_landed_the_hourly_run_gives_its_run_back_and_bills_the_period_the_hour_after(self, races: Races) -> None:
    races.fates["insert#1"] = "refused"
    await races.job_at(JOB)
    assert "Nytt försök görs automatiskt" in await races.says()
    later, _, _ = await races.carry_on()
    assert len([r["invoiceId"] for r in later]) == 1
    assert await races.periods() == [JULY]


# ── accounted#213: the cuts the first version still let through ──────────────────────────────────────────────────


class TestAHeaderInsertErrorIsSettledByReadingTheRowBack:
  async def test_the_insert_committed_but_the_connection_was_lost_at_commit_the_hourly_run_finds_it_and_bills_july_once(self, races: Races) -> None:
    races.fates["insert#1"] = "pgrst001"
    await races.job_at(JOB)
    await races.carry_on()
    assert await races.periods() == [JULY]
    await expect_moved_on(races)

  async def test_the_same_by_hand_the_run_goes_on_with_the_invoice_it_finds(self, races: Races) -> None:
    races.fates["insert#1"] = "pgrst001"
    first = await races.run_now_at(DAY_BEFORE)
    if not first.is_success:
      await races.run_now()
    assert await races.periods() == [JULY]
    assert first.status_code == 200

  async def test_a_replayed_insert_answered_23505_on_the_id_this_run_gave_it_is_found_and_billed_once(self, races: Races) -> None:
    races.fates["insert#1"] = "dup"
    await races.job_at(JOB)
    await races.carry_on()
    assert await races.periods() == [JULY]
    assert await races.dates() == ("2026-08-06", AUGUST)


class TestARunThatWasDueMovesTheDateOneIntervalPastIt:
  async def test_a_hold_resolved_by_hand_after_the_next_date_has_passed_that_date_is_not_swallowed(self, races: Races) -> None:
    races.fates["insert#1"] = "down"  # the job cannot tell whether its July invoice landed
    await races.job_at(JOB)
    races.fates.clear()
    await races.job_at("2026-08-06T08:30:00+00:00")  # still held on August's date
    # 10 August: a person finds no July invoice and bills it by hand.
    res = await races.run_now_at("2026-08-10T08:00:00+00:00")
    await races.job_at("2026-08-10T09:30:00+00:00")
    assert res.status_code == 200
    assert "Ingen faktura skapades den 2026-08-06" in await races.says()
    assert await races.dates() == ("2026-09-06", AUGUST)
    # The person bills August from what the schedule says, and September comes on its date.
    await races.person_acts("2026-08-10T10:00:00+00:00")
    await races.job_at("2026-09-06T08:30:00+00:00")
    assert await races.periods() == [JULY, AUGUST, SEPTEMBER]


class TestTheClosingWarningIsWrittenOnlyWhileTheScheduleHoldsThisRunsRecord:
  async def test_the_button_claims_while_the_hourly_run_sends_and_is_killed_after_its_insert_its_held_warning_stays(self, races: Races) -> None:
    await races.set(auto_send=True)
    races.freeze_lines_insert = 2  # the click's invoice lines never answer: frozen, then killed

    async def click() -> None:
      races.click()
      await asyncio.wait_for(races.frozen.wait(), 30)

    races.during_send = click
    await races.job_at(JOB)
    next_day = await races.job_at("2026-07-07T08:30:00+00:00")
    august = await races.job_at("2026-08-06T08:30:00+00:00")
    # July from the hourly run; August as the click's draft, which its schedule does not record.
    assert await races.periods() == [JULY, AUGUST]
    assert (await races.says()).endswith(HELD)
    assert next_day.results == []
    assert skips(august.results) == ["held_for_a_person"]


class TestTheButtonThatLosesItsClaimMidRunSaysARunIsInProgress:
  async def test_two_tabs_the_one_whose_claim_was_taken_gets_409_not_try_again(self, races: Races) -> None:
    second: list[httpx.Response] = []

    async def click() -> None:
      second.append(await races.run_now())

    races.during_insert[1] = click
    first = await races.run_now_at(DAY_BEFORE)
    # A person told the server failed tries again.
    if first.status_code >= 500:
      await races.run_now()
    assert await races.periods() == [JULY]
    assert second[0].status_code == 200
    assert (first.status_code, first.json()["error"]["code"]) == (409, "RECURRING_RUN_IN_PROGRESS")


class TestAnEditNeverLiftsAHold:
  """A hold means the period's invoice may exist unrecorded. An edit cannot tell, so it never lifts one. "Skapa faktura nu"
  and pausing and activating, the held text's two ways out, are where a person says which case it is."""

  @pytest_asyncio.fixture(autouse=True)
  async def _held(self, races: Races) -> None:
    # July's draft landed, its answer did not, and nobody could read it back.
    races.fates |= {"insert#1": "lost", "readback#1": "down"}
    await races.job_at(JOB)
    races.fates.clear()
    await races.expect_held()
    assert await races.periods() == [JULY]

  async def test_the_person_moves_the_next_run_to_6_august_held_on_that_date_too(self, races: Races) -> None:
    res = await races.edit({"next_run_date": "2026-08-06"}, "2026-07-07T08:00:00+00:00")
    august = await races.job_at("2026-08-06T08:30:00+00:00")
    assert await races.periods() == [JULY]
    assert res.status_code == 200
    assert (await races.says()).endswith(HELD)
    assert skips(august.results) == ["held_for_a_person"]

  async def test_a_new_day_of_the_month_recomputes_the_run_date_held_on_that_date_too(self, races: Races) -> None:
    await races.edit({"day_of_month": 10}, "2026-07-07T08:00:00+00:00")
    tenth = await races.job_at("2026-07-10T08:30:00+00:00")
    assert await races.periods() == [JULY]
    assert (await races.says()).endswith(HELD)
    assert skips(tenth.results) == ["held_for_a_person"]

  async def test_a_new_period_start_or_name_keeps_the_hold(self, races: Races) -> None:
    await races.edit({"period_start": AUGUST}, "2026-07-07T08:00:00+00:00")
    await races.edit({"name": "Förvaltning, nytt namn"}, "2026-07-07T08:01:00+00:00")
    next_day = await races.job_at("2026-07-08T08:30:00+00:00")
    assert (await races.says()).endswith(HELD)
    assert skips(next_day.results) == ["held_for_a_person"]
    assert await races.periods() == [JULY]


class TestTheStaleRollWritesOnlyWhileTheScheduleIsAsTheJobReadIt:
  async def test_the_button_records_between_the_jobs_read_and_its_roll_no_false_warning_over_its_record(self, races: Races) -> None:
    # 6 June was missed (an outage); not held.
    await races.set(next_run_date=date(2026, 6, 6), period_start=date(2026, 6, 1), last_run_at=datetime(2026, 5, 6, 6, 30, tzinfo=UTC))

    # The job's read just after midnight on 7 June; while it is on its way, a person bills June by hand.
    async def bill() -> None:
      await races.run_now_at("2026-06-06T22:00:01+00:00")

    races.during_due_read = bill
    body = await races.job_at("2026-06-06T22:00:00+00:00")
    after_the_job = await races.says()
    await races.person_acts("2026-06-07T07:00:00+00:00")
    assert await races.periods() == ["2026-06-01"]
    assert "Ingen faktura skapades" not in after_the_job
    assert await races.dates() == ("2026-07-06", JULY)
    assert skips(body.results) == ["claimed_by_concurrent_run"]


# ── #206: a draft a run could not remove keeps the held warning about it ─────────────────────────────────────────


class TestADraftARunCouldNotRemoveKeepsTheHeldWarningAboutIt:
  @pytest.fixture(autouse=True)
  def _cannot_remove(self, races: Races) -> None:
    races.fates["delete#1"] = "down"  # the hourly run's draft cannot be removed

  @staticmethod
  def _click_during_the_insert(races: Races, click_update: int) -> None:
    """The click goes as far as the `click_update`-th schedule write while the hourly run's header insert is on its way, and
    the hourly run goes on a second later."""

    async def click() -> None:
      reached = asyncio.Event()

      async def signal() -> None:
        reached.set()

      races.after_update[click_update] = signal
      races.click()
      await asyncio.wait_for(reached.wait(), 30)
      races.now += timedelta(seconds=1)

    races.during_insert[1] = click

  async def test_the_click_does_not_record_over_the_kept_warning_and_july_has_one_invoice(self, races: Races) -> None:
    kept = asyncio.Event()

    async def job_kept() -> None:
      kept.set()

    async def wait_kept() -> None:
      await asyncio.wait_for(kept.wait(), 30)

    self._click_during_the_insert(races, 2)
    # Update #3 is the hourly run's record (its claim is gone), #4 its kept warning; the click's own header insert goes out
    # only after that.
    races.after_update[4] = job_kept
    races.during_insert[2] = wait_kept
    first = await races.job_at(JOB)
    res = await races.clicks[0]
    assert first.failed == 1
    # The click finds its claim gone and removes its own draft.
    assert res.status_code == 409
    assert await races.periods() == [JULY]
    await races.expect_held()
    assert "Körningen 2026-07-06 avbröts" in await races.says()
    later, next_day, _ = await races.carry_on()
    assert (skips(later), skips(next_day)) == (["already_ran_today"], ["held_for_a_person"])
    assert await races.periods() == [JULY]

  async def test_the_click_recorded_first_the_answer_of_its_send_does_not_replace_the_kept_warning(self, races: Races) -> None:
    await races.set(auto_send=True)
    kept = asyncio.Event()

    async def job_kept() -> None:
      kept.set()

    async def wait_kept() -> None:
      await asyncio.wait_for(kept.wait(), 30)

    self._click_during_the_insert(races, 3)
    # Update #4 is the hourly run's record (its claim is gone), #5 its kept warning; the click's mail goes out only after
    # that.
    races.after_update[5] = job_kept
    races.during_send = wait_kept
    first = await races.job_at(JOB)
    res = await races.clicks[0]
    assert first.failed == 1
    assert res.status_code == 200
    # July twice: the click's invoice, sent, and the hourly run's draft beside it, which the schedule still asks a person
    # to look for.
    assert await races.periods() == [JULY, JULY]
    assert len(races.sent) == 1
    assert await races.dates() == ("2026-08-06", AUGUST)
    says = await races.says()
    assert "Körningen 2026-07-06 avbröts" in says
    assert says.endswith(HELD)
    august = await races.job_at("2026-08-06T08:30:00+00:00")
    assert skips(august.results) == ["held_for_a_person"]


# ── route-held-runs.test.ts ──────────────────────────────────────────────────────────────────────────────────────


class TestTheJobCutShortNeverBillsItsPeriodTwice:
  async def test_as_a_control_a_run_that_goes_through_bills_the_period_once_and_moves_the_schedule_on(self, races: Races) -> None:
    await races.job_at(JOB)
    later, next_day, _ = await races.carry_on()
    assert await races.invoice_ids() == [str((await races.row())["last_invoice_id"])]
    await expect_moved_on(races)
    assert (later, next_day) == ([], [])

  async def test_the_claims_answer_lost_after_it_landed_nothing_is_created_and_the_schedule_waits_for_a_person(self, races: Races) -> None:
    races.fates["update#1"] = "lost"
    await races.job_at(JOB)
    later, next_day, _ = await races.carry_on()
    assert races.counts["insert"] == 0
    await races.expect_held()
    assert (skips(later), skips(next_day)) == (["already_ran_today"], ["held_for_a_person"])

  async def test_the_records_answer_lost_after_it_landed_the_read_back_finds_it_and_the_run_goes_on(self, races: Races) -> None:
    races.fates["update#2"] = "lost"
    await races.job_at(JOB)
    await races.carry_on()
    assert races.counts["insert"] == 1
    # No kept warning: the run finished as if the answer had arrived (accounted#211).
    assert await races.invoice_ids() == [str((await races.row())["last_invoice_id"])]
    await expect_moved_on(races)

  async def test_the_holds_answer_lost_after_it_landed_the_draft_is_kept_and_the_schedule_held(self, races: Races) -> None:
    races.fates |= {"update#2": "down", "update#3": "lost"}  # the record never landed, the hold did
    await races.job_at(JOB)
    later, next_day, day_after = await races.carry_on()
    assert races.counts["insert"] == 1
    assert await races.periods() == [JULY]
    await races.expect_held()
    assert [skips(r) for r in (later, next_day, day_after)] == [["already_ran_today"], ["held_for_a_person"], ["held_for_a_person"]]

  async def test_the_database_down_for_the_record_the_hold_and_the_warning_the_claim_holds_the_schedule(self, races: Races) -> None:
    races.fates |= {"update#2": "down", "update#3": "down", "update#4": "down"}
    await races.job_at(JOB)
    later, next_day, _ = await races.carry_on()
    assert races.counts["insert"] == 1
    assert await races.periods() == [JULY]
    # The claim's own warning, written before anything was created, holds it.
    await races.expect_held()
    assert (await races.says()).startswith("Körningen 2026-07-06 avslutades inte.")
    assert (skips(later), skips(next_day)) == (["already_ran_today"], ["held_for_a_person"])


class TestTheJobCutShortByAKillAfterEachStep:
  async def test_after_the_claim_nothing_was_created_and_the_schedule_waits_for_a_person(self, races: Races) -> None:
    races.kill_after_update = 1
    await races.job_at(JOB)
    await races.carry_on()
    assert await races.invoice_ids() == []
    await races.expect_held()

  async def test_after_the_invoice_was_created_before_the_record_one_invoice_the_schedule_held(self, races: Races) -> None:
    races.kill_after = "insert"
    await races.job_at(JOB)
    await races.carry_on()
    assert races.counts["insert"] == 1
    assert await races.periods() == [JULY]
    await races.expect_held()

  async def test_after_the_record_the_period_is_billed_once_and_the_schedule_has_moved_on(self, races: Races) -> None:
    races.kill_after_update = 2
    await races.job_at(JOB)
    await races.carry_on()
    assert races.counts["insert"] == 1
    assert await races.periods() == [JULY]
    assert await races.dates() == ("2026-08-06", AUGUST)

  async def test_after_the_hold_the_draft_is_kept_and_the_schedule_held(self, races: Races) -> None:
    races.fates["update#2"] = "down"
    races.kill_after_update = 3
    await races.job_at(JOB)
    await races.carry_on()
    assert races.counts["insert"] == 1
    assert await races.periods() == [JULY]
    await races.expect_held()

  async def test_after_the_draft_was_removed_before_the_release_no_invoice_the_schedule_held(self, races: Races) -> None:
    races.fates["update#2"] = "down"
    races.kill_after = "delete"
    await races.job_at(JOB)
    await races.carry_on()
    assert (races.counts["insert"], races.counts["delete"]) == (1, 1)
    # Nothing billed behind a person's back.
    assert await races.periods() == []
    await races.expect_held()

  async def test_after_the_release_the_next_hour_bills_the_period_once(self, races: Races) -> None:
    races.fates["update#2"] = "down"
    races.kill_after_update = 4
    await races.job_at(JOB)
    later, _, _ = await races.carry_on()
    # The first draft is gone; the retry made the period's one invoice.
    assert races.counts["insert"] == 2
    invoices = await races.invoice_ids()
    assert len(invoices) == 1
    assert [r["invoiceId"] for r in later] == invoices
    await expect_moved_on(races)
    assert str((await races.row())["last_invoice_id"]) == invoices[0]
