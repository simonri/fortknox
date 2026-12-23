"""Port of src/app/api/bookkeeping/auto-lock/cron/__tests__/route.test.ts (10): the nightly automatic lock,
"Automatisk låsning efter" (company_settings.auto_lock_period_days), against the bookkeeping.auto_lock actor's job.

The job runs through the real settings service on real rows, so the cases also pin what the service is asked for: a
save that replaces only the lock date the job read, and that names the job, never a person. The tax module's deadline
helpers the service reaches are replaced only while they are stubs.

- "returns 401 without the cron secret": no HTTP route takes the job's place (PLAN 4.5); the case is the actor's
  declaration here (its schedule and that no route serves the path).
- "pages past the 1000-row cap": the list is one query here; the case keeps its volume.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import dramatiq
import pytest
from api.bookkeeping import accruals_service
from api.bookkeeping import jobs as bookkeeping_jobs
from api.common.structured_errors import get_error_entry
from api.companies import settings_service
from api.deadlines import service as tax_deadlines
from api.events.bus import event_bus
from api.events.cron.scheduled_jobs import SCHEDULED_JOBS
from api.models.user import User
from api.tests.tenancy.conftest import fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NIGHT = datetime(2026, 11, 17, 1, 40, tzinfo=UTC)


class Job:
  """The job's world: the companies in list order, the clock and the lock events it fired."""

  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session = session
    self.user = user
    self.now_ms = NIGHT.timestamp() * 1000
    self.emitted: list[Any] = []

  async def company(self, days: int | None, locked_through: str | None, *, archived: bool = False, **settings: Any) -> UUID:
    company_id = await make_company(self.session, self.user, active=False)
    columns = "".join(f", {k}" for k in settings)
    values = "".join(f", :{k}" for k in settings)
    await self.session.execute(
      text(f"""
        INSERT INTO company_settings (company_id, user_id, company_name, entity_type, auto_lock_period_days, bookkeeping_locked_through{columns})
        VALUES (:c, :u, 'Test AB', 'aktiebolag', :days, :lock{values})
      """),
      {"c": company_id, "u": self.user.id, "days": days, "lock": date.fromisoformat(locked_through) if locked_through else None, **settings},
    )
    if archived:
      await self.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})
    return company_id

  async def lock_date(self, company_id: UUID) -> str | None:
    value = (await self.session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one()
    return value.isoformat() if value else None


@pytest.fixture
def job(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Any:
  state = Job(session, user)

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *args: Any) -> None:
      return None

  async def commit() -> None:
    return None

  async def on_lock(payload: Any, _session: Any = None) -> None:
    state.emitted.append(getattr(payload, "payload", payload))

  monkeypatch.setattr(bookkeeping_jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(bookkeeping_jobs, "today_iso_stockholm", lambda: "2026-11-17")
  monkeypatch.setattr("api.common.cron_context._now_ms", lambda: state.now_ms)
  monkeypatch.setattr(accruals_service, "now_ms", lambda: state.now_ms)
  monkeypatch.setattr(session, "commit", commit)
  fake_while_stubbed(monkeypatch, tax_deadlines, "has_tax_relevant_fields", lambda _body: False, {})
  fake_while_stubbed(monkeypatch, tax_deadlines, "should_regenerate_tax_deadlines", lambda _changed, _count: False, False, 5)
  unsubscribe = event_bus.on("period.lock_date_changed", on_lock)
  yield state
  unsubscribe()


def test_runs_nightly_as_an_actor_and_no_route_serves_it(app: FastAPI) -> None:
  assert "bookkeeping.auto_lock" in dramatiq.get_broker().get_declared_actors()
  scheduled = next(j for j in SCHEDULED_JOBS if j.path == "/api/bookkeeping/auto-lock/cron")
  assert scheduled.schedule == "40 1 * * *"
  assert not [r for r in app.routes if "auto-lock" in getattr(r, "path", "")]


@pytest.mark.asyncio
class TestAutoLock:
  async def test_moves_a_missing_or_earlier_lock_date_to_the_floor_and_leaves_one_at_or_past_it_alone(self, job: Job) -> None:
    none = await job.company(30, None)
    early = await job.company(90, "2024-12-31")
    # Where last night's run left it: a second run writes nothing.
    at_floor = await job.company(30, "2026-09-30")
    past = await job.company(60, "2026-10-31")

    summary = await bookkeeping_jobs.auto_lock_bookkeeping()

    assert summary == bookkeeping_jobs.AutoLockSummary(
      date="2026-11-17", companies_with_auto_lock=4, moved=2, changed_meanwhile=0, not_reached=0, failed=0, failures=[]
    )
    assert [await job.lock_date(c) for c in (none, early, at_floor, past)] == ["2026-09-30", "2026-07-31", "2026-09-30", "2026-10-31"]
    assert {e.company_id for e in job.emitted} == {str(none), str(early)}

  async def test_reads_live_companies_with_the_setting_on(self, job: Job) -> None:
    off = await job.company(None, None)
    archived = await job.company(30, None, archived=True)
    summary = await bookkeeping_jobs.auto_lock_bookkeeping()
    assert (summary.companies_with_auto_lock, summary.moved) == (0, 0)
    assert [await job.lock_date(c) for c in (off, archived)] == [None, None]

  async def test_fires_period_lock_date_changed_as_the_automatic_lock_forward_filed_under_the_company_creator(self, job: Job) -> None:
    company_id = await job.company(30, "2025-12-31")
    await bookkeeping_jobs.auto_lock_bookkeeping()
    [event] = job.emitted
    assert event.model_dump(mode="json", by_alias=True) == {
      "previousLockDate": "2025-12-31",
      "lockDate": "2026-09-30",
      "direction": "forward",
      "via": "auto_lock",
      "reopenedFiledVatPeriods": [],
      "userId": str(job.user.id),
      "companyId": str(company_id),
    }
    # The audit log names the job, not the creator.
    actor = (
      await job.session.execute(
        text("SELECT actor_type, actor_label FROM audit_log WHERE company_id = :c AND table_name = 'company_settings' AND action = 'UPDATE'"),
        {"c": company_id},
      )
    ).one()
    assert tuple(actor) == ("cron", "cron.bookkeeping_auto_lock")

  async def test_never_moves_back_a_lock_date_somebody_saved_after_the_list_was_read_and_sends_no_event_for_it(
    self, job: Job, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    moved = await job.company(30, None)
    raced = await job.company(30, None)
    next_ = await job.company(30, None)
    real = settings_service.update_company_settings
    await job.session.execute(
      text(f"""
        CREATE FUNCTION pg_temp.skip_raced() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF NEW.company_id = '{raced}' THEN RETURN NULL; END IF; RETURN NEW; END $$
      """)
    )
    # The update's condition matches no row for `raced`: the date changed between the service's read and its write.
    await job.session.execute(text("CREATE TRIGGER skip_raced BEFORE UPDATE ON company_settings FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_raced()"))

    async def update(session: AsyncSession, company_id: UUID, *args: Any, **kwargs: Any) -> Any:
      if company_id == moved:
        # Somebody locked through October before the job reached the company.
        await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = DATE '2026-10-31' WHERE company_id = :c"), {"c": moved})
      return await real(session, company_id, *args, **kwargs)

    monkeypatch.setattr(settings_service, "update_company_settings", update)
    summary = await bookkeeping_jobs.auto_lock_bookkeeping()

    assert (summary.moved, summary.changed_meanwhile, summary.failed) == (1, 2, 0)
    assert [e.company_id for e in job.emitted] == [str(next_)]
    assert await job.lock_date(moved) == "2026-10-31"

  async def test_counts_a_company_that_fails_with_its_reason_and_goes_on_with_the_rest(self, job: Job) -> None:
    held = await job.company(30, None)
    # The service refuses every save of a row whose stored reminder levels are out of order (a CHECK keeps new ones out).
    await job.session.execute(text("ALTER TABLE company_settings DROP CONSTRAINT company_settings_reminder_days_check"))
    refused = await job.company(30, None, reminder_days_level_1=30, reminder_days_level_2=15)
    next_ = await job.company(90, None)
    # The database refuses to lock more while an SIE import holds a period.
    await job.session.execute(
      text(f"""
        CREATE FUNCTION pg_temp.hold() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.company_id = '{held}' THEN
            RAISE EXCEPTION 'SIE_IMPORT_HOLD: importen måste slutföras innan bokföringen låses' USING ERRCODE = '55000';
          END IF;
          RETURN NEW;
        END $$
      """)
    )
    await job.session.execute(text("CREATE TRIGGER hold BEFORE UPDATE ON company_settings FOR EACH ROW EXECUTE FUNCTION pg_temp.hold()"))

    summary = await bookkeeping_jobs.auto_lock_bookkeeping()

    entry = get_error_entry("SETTINGS_REMINDER_DAYS_ORDER")
    assert entry is not None
    assert (summary.moved, summary.failed) == (1, 2)
    assert {f["company_id"]: f["error"] for f in summary.failures} == {
      str(held): "Lock date not moved: SIE_IMPORT_HOLD: importen måste slutföras innan bokföringen låses",
      str(refused): entry.message_sv,
    }
    assert [e.company_id for e in job.emitted] == [str(next_)]

  async def test_is_not_stopped_by_a_company_whose_setting_holds_an_absurd_number_of_days(self, job: Job) -> None:
    # The column takes any integer; this one is no date any number of days back.
    absurd = await job.company(2_147_483_647, None)
    next_ = await job.company(30, None)
    summary = await bookkeeping_jobs.auto_lock_bookkeeping()
    assert (summary.companies_with_auto_lock, summary.moved, summary.failed) == (2, 1, 0)
    assert [await job.lock_date(c) for c in (absurd, next_)] == [None, "2026-09-30"]

  async def test_reads_past_1000_companies_so_none_is_left_out(self, job: Job) -> None:
    await job.session.execute(text("SET LOCAL session_replication_role = replica"))
    await job.session.execute(
      text("""
        WITH c AS (
          INSERT INTO companies (id, name, entity_type, created_by)
          SELECT ('00000000-0000-4000-8000-' || lpad(i::text, 12, '0'))::uuid, 'Co ' || i, 'aktiebolag', :u FROM generate_series(1, 1000) i
          RETURNING id
        )
        INSERT INTO company_settings (company_id, user_id, company_name, entity_type, auto_lock_period_days, bookkeeping_locked_through)
        SELECT id, :u, 'x', 'aktiebolag', 30, DATE '2026-09-30' FROM c
      """),
      {"u": job.user.id},
    )
    await job.session.execute(text("SET LOCAL session_replication_role = origin"))
    last = await job.company(30, None)
    summary = await bookkeeping_jobs.auto_lock_bookkeeping()
    assert (summary.companies_with_auto_lock, summary.moved) == (1001, 1)
    assert await job.lock_date(last) == "2026-09-30"

  async def test_starts_no_company_past_its_time_budget_and_says_how_many_are_left(self, job: Job) -> None:
    for _ in range(3):
      await job.company(30, None)

    async def slow(_payload: Any, _session: Any = None) -> None:
      # The first company's move takes the run past its budget.
      job.now_ms = NIGHT.timestamp() * 1000 + 241_000

    unsubscribe = event_bus.on("period.lock_date_changed", slow)
    try:
      summary = await bookkeeping_jobs.auto_lock_bookkeeping()
    finally:
      unsubscribe()
    assert (summary.moved, summary.not_reached, summary.failed) == (1, 2, 0)

  async def test_raises_when_the_companies_cannot_be_read(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bookkeeping_jobs, "_AUTO_LOCK_COMPANIES", text("SELECT 1 / 0"))
    with pytest.raises(Exception, match="division by zero"):
      await bookkeeping_jobs.auto_lock_bookkeeping()
    assert job.emitted == []
