"""Ports of the accrual route tests:

- src/app/api/bookkeeping/accruals/__tests__/list.test.ts (2)
- src/app/api/bookkeeping/accruals/[id]/dissolve/__tests__/route.test.ts (6)
- src/app/api/bookkeeping/accruals/post-due/__tests__/route.test.ts (2)
- src/app/api/bookkeeping/accruals/post-due/cron/__tests__/route.test.ts (9), against the bookkeeping.accruals_post_due
  actor

The list reads real schedule rows. The dissolve cases replace dissolve_schedule_now as the TS mocked
dissolveScheduleNow; the cron cases replace post_due_installments and the due-installment read as the TS mocked the
service and the Supabase chain.
"""

import time
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import accruals_service
from api.bookkeeping import jobs as bookkeeping_jobs
from api.bookkeeping.accruals_compute import deferral_release_date, first_of_month
from api.bookkeeping.accruals_errors import AccrualNothingToDissolveError, AccrualScheduleNotActiveError, AccrualScheduleNotFoundError
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# ── GET /bookkeeping/accruals ────────────────────────────────────────────────────────────────────────────────


async def insert_schedule(session: AsyncSession, company_id: UUID, user_id: UUID, installments: list[tuple[str, str]], *, status: str = "active") -> UUID:
  """A schedule with its installments ((period_month, status) pairs). Its source invoice and the posted installments'
  journal entries are not part of what the list reads, so the foreign keys are off while it is inserted (as the TS
  queued the rows)."""
  schedule_id = uuid4()
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("""
      INSERT INTO accrual_schedules (id, user_id, company_id, direction, supplier_invoice_id, balance_account, target_account,
                                     total_amount, period_start, period_end, months, status)
      VALUES (:id, :u, :c, 'expense', :si, '1790', '5010', 3000, DATE '2020-01-01', DATE '2020-03-31', 3, :s)
    """),
    {"id": schedule_id, "u": user_id, "c": company_id, "si": uuid4(), "s": status},
  )
  for month, installment_status in installments:
    await session.execute(
      text("""
        INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount, status, journal_entry_id)
        VALUES (:u, :c, :s, CAST(:m AS text)::date, 1000, :st, CASE WHEN :st = 'posted' THEN CAST(:je AS uuid) END)
      """),
      {"u": user_id, "c": company_id, "s": schedule_id, "m": month, "st": installment_status, "je": str(uuid4())},
    )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return schedule_id


class TestListAccruals:
  async def test_returns_400_for_an_unknown_status_filter(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/bookkeeping/accruals", params={"status": "garbage"})).status_code == 400

  async def test_lists_schedules_and_counts_due_pending_installments(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_schedule(session, company, user.id, [("2020-01-01", "pending"), ("2099-01-01", "pending"), ("2020-02-01", "posted")])
    res = await client.get("/bookkeeping/accruals")
    assert res.status_code == 200
    body = res.json()
    assert len(body["data"]) == 1
    # Only the past-month pending installment counts as due.
    assert body["due_count"] == 1
    assert [i["period_month"] for i in body["data"][0]["installments"]] == ["2020-01-01", "2020-02-01", "2099-01-01"]

  async def test_filters_on_status_and_all_lists_every_schedule(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_schedule(session, company, user.id, [("2020-01-01", "pending")])
    await insert_schedule(session, company, user.id, [("2020-01-01", "cancelled")], status="cancelled")
    assert len((await client.get("/bookkeeping/accruals")).json()["data"]) == 1
    assert len((await client.get("/bookkeeping/accruals", params={"status": "all"})).json()["data"]) == 2
    cancelled = (await client.get("/bookkeeping/accruals", params={"status": "cancelled"})).json()
    assert [s["status"] for s in cancelled["data"]] == ["cancelled"]
    assert cancelled["due_count"] == 0


  async def test_filters_on_the_schedules_of_one_invoice(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # Head's ?supplier_invoice_id= / ?invoice_id= (an invoice page's "Ändra periodisering"); not a TS case.
    mine = await insert_schedule(session, company, user.id, [("2020-01-01", "pending")])
    await insert_schedule(session, company, user.id, [("2020-01-01", "pending")])
    supplier_invoice_id = (await session.execute(text("SELECT supplier_invoice_id FROM accrual_schedules WHERE id = :id"), {"id": mine})).scalar_one()
    body = (await client.get("/bookkeeping/accruals", params={"supplier_invoice_id": str(supplier_invoice_id)})).json()
    assert [s["id"] for s in body["data"]] == [str(mine)]
    assert (await client.get("/bookkeeping/accruals", params={"invoice_id": str(uuid4())})).json()["data"] == []
    assert (await client.get("/bookkeeping/accruals", params={"invoice_id": "not-a-uuid"})).status_code == 400

  async def test_counts_a_deferral_month_due_only_from_its_release_day(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # installmentDueDate: this month is due on its release day, not on its first; not a TS case.
    schedule = await insert_schedule(session, company, user.id, [("2020-01-01", "pending")])
    this_month = first_of_month(today_iso_stockholm())
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(
      text("""
        INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount)
        VALUES (:u, :c, :s, CAST(:m AS text)::date, 1000)
      """),
      {"u": user.id, "c": company, "s": schedule, "m": this_month},
    )
    await session.execute(text("UPDATE accrual_schedules SET release_day = 31 WHERE id = :id"), {"id": schedule})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    due_on_release_day = deferral_release_date(this_month, 31) <= today_iso_stockholm()
    assert (await client.get("/bookkeeping/accruals")).json()["due_count"] == (2 if due_on_release_day else 1)


# ── POST /bookkeeping/accruals/{id}/dissolve ─────────────────────────────────────────────────────────────────


def dissolve_raises(monkeypatch: pytest.MonkeyPatch, *, returns: Any = None, raises: BaseException | None = None) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def fake(*args: Any, **kwargs: Any) -> Any:
    calls.append(args)
    if raises is not None:
      raise raises
    return returns

  monkeypatch.setattr(accruals_service, "dissolve_schedule_now", fake)
  return calls


DISSOLVE = "/bookkeeping/accruals/sched-1/dissolve"


class TestDissolve:
  async def test_returns_the_dissolution_result_on_success(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = dissolve_raises(monkeypatch, returns=accruals_service.DissolveResult(journal_entry_id="je-1", amount=2000))  # type: ignore[arg-type]
    res = await client.post(DISSOLVE)
    assert res.status_code == 200
    assert res.json()["data"] == {"journalEntryId": "je-1", "amount": 2000}
    assert calls[0][1:] == (company, user.id, "sched-1")

  async def test_maps_the_typed_not_found_error_to_404_accrual_not_found(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    dissolve_raises(monkeypatch, raises=AccrualScheduleNotFoundError())
    res = await client.post(DISSOLVE)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ACCRUAL_NOT_FOUND"

  async def test_maps_the_typed_not_active_error_to_400_accrual_not_active(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    dissolve_raises(monkeypatch, raises=AccrualScheduleNotActiveError("cancelled"))
    res = await client.post(DISSOLVE)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCRUAL_NOT_ACTIVE"
    assert res.json()["error"]["details"]["currentStatus"] == "cancelled"

  async def test_maps_the_typed_nothing_to_dissolve_error_to_400(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    dissolve_raises(monkeypatch, raises=AccrualNothingToDissolveError())
    res = await client.post(DISSOLVE)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCRUAL_NOTHING_TO_DISSOLVE"

  async def test_falls_back_to_accrual_dissolve_failed_for_untyped_errors_carrying_a_swedish_reason_as_is(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    dissolve_raises(monkeypatch, raises=ValueError("Ingen öppen räkenskapsperiod för 2026-01-01"))
    res = await client.post(DISSOLVE)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCRUAL_DISSOLVE_FAILED"
    assert res.json()["error"]["details"]["reason"] == "Ingen öppen räkenskapsperiod för 2026-01-01"

  async def test_falls_back_to_accrual_dissolve_failed_with_the_generic_reason_for_untyped_technical_errors(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    dissolve_raises(monkeypatch, raises=ValueError("boom"))
    res = await client.post(DISSOLVE)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCRUAL_DISSOLVE_FAILED"
    assert res.json()["error"]["details"]["reason"] == "Något gick fel. Försök igen, och kontakta support om det fortsätter."


# ── POST /bookkeeping/accruals/post-due (post-due/__tests__/route.test.ts) ──────────────────────────────────


class TestPostDue:
  async def test_posts_for_the_active_company_as_the_acting_user(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[tuple[Any, ...]] = []

    async def fake(session: AsyncSession, company_id: UUID, **kwargs: Any) -> accruals_service.PostDueResult:
      calls.append((company_id, kwargs))
      return accruals_service.PostDueResult(posted=2, failed=1, skipped=0, errors=[{"installmentId": "i1", "message": "låst"}])

    monkeypatch.setattr(accruals_service, "post_due_installments", fake)
    res = await client.post("/bookkeeping/accruals/post-due")
    assert res.status_code == 200
    assert res.json() == {"data": {"posted": 2, "failed": 1, "skipped": 0, "errors": [{"installmentId": "i1", "message": "låst"}]}}
    assert calls == [(company, {"user_id": user.id})]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/bookkeeping/accruals/post-due")).status_code == 401


# ── bookkeeping.accruals_post_due (the cron) ─────────────────────────────────────────────────────────────────


class Cron:
  def __init__(self) -> None:
    self.due: list[UUID] | Exception = []
    self.outcomes: list[accruals_service.PostDueResult | Exception] = []
    self.called: list[UUID] = []
    self.kwargs: list[dict[str, Any]] = []
    self.order: list[str] = []
    self.sweep: accruals_service.AbandonedDraftsResult | Exception = accruals_service.AbandonedDraftsResult()
    self.sweeps = 0
    # Run while a company posts (the TS's mockImplementationOnce), before its outcome is popped.
    self.on_post: Any = None


@pytest.fixture
def cron(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Cron:
  state = Cron()

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *args: Any) -> None:
      return None

  async def due(today_iso: str) -> list[UUID]:
    if isinstance(state.due, Exception):
      raise state.due
    return list(dict.fromkeys(state.due))

  async def post(post_session: AsyncSession, company_id: UUID, **kwargs: Any) -> accruals_service.PostDueResult:
    state.called.append(company_id)
    state.kwargs.append(kwargs)
    state.order.append("post")
    if state.on_post is not None:
      state.on_post(kwargs)
    outcome = state.outcomes.pop(0)
    if isinstance(outcome, Exception):
      raise outcome
    return outcome

  async def sweep(sweep_session: AsyncSession) -> accruals_service.AbandonedDraftsResult:
    state.sweeps += 1
    state.order.append("sweep")
    if isinstance(state.sweep, Exception):
      raise state.sweep
    return state.sweep

  async def commit() -> None:
    return None

  monkeypatch.setattr(bookkeeping_jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(bookkeeping_jobs, "due_company_ids", due)
  monkeypatch.setattr(bookkeeping_jobs.accruals_service, "post_due_installments", post)
  monkeypatch.setattr(bookkeeping_jobs.accruals_service, "cancel_abandoned_accrual_drafts", sweep)
  monkeypatch.setattr(session, "commit", commit)
  return state


def ok(posted: int) -> accruals_service.PostDueResult:
  return accruals_service.PostDueResult(posted=posted)


C1, C2 = UUID("00000000-0000-4000-8000-000000000001"), UUID("00000000-0000-4000-8000-000000000002")


class TestAccrualPostingCron:
  async def test_runs_once_per_distinct_company_and_aggregates_results(self, cron: Cron) -> None:
    cron.due = [C1, C1, C2]
    cron.outcomes = [ok(2), ok(1)]
    summary = await bookkeeping_jobs.post_due_accruals()
    assert cron.called == [C1, C2]
    assert (summary.total, summary.succeeded) == (2, 2)
    assert summary.not_reached == 0
    assert summary.results == [
      {"companyId": str(C1), "posted": 2, "failed": 0, "skipped": 0},
      {"companyId": str(C2), "posted": 1, "failed": 0, "skipped": 0},
    ]

  async def test_reads_every_due_installment_so_no_company_is_starved(self, session: AsyncSession, user: User, company: UUID) -> None:
    # Accounted paged past PostgREST's 1000-row cap; the port reads the due installments in one query. 1000 rows of
    # one company before a second company's row: both companies come back, in first-seen order.
    other = uuid4()
    await session.execute(
      text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Andra AB', 'aktiebolag', :u)"), {"id": other, "u": user.id}
    )
    first = await insert_schedule(session, company, user.id, [])
    second = await insert_schedule(session, other, user.id, [])
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    rows = [
      {"u": user.id, "c": company, "s": first, "m": f"{2000 + i // 12}-{i % 12 + 1:02d}-01", "id": f"00000000-0000-4000-8000-{i:012d}"} for i in range(1000)
    ]
    await session.execute(
      text(
        "INSERT INTO accrual_schedule_installments (id, user_id, company_id, schedule_id, period_month, amount)"
        + " VALUES (CAST(:id AS uuid), :u, :c, :s, CAST(:m AS text)::date, 1)"
      ),
      rows,
    )
    await session.execute(
      text(
        "INSERT INTO accrual_schedule_installments (id, user_id, company_id, schedule_id, period_month, amount)"
        + " VALUES ('ffffffff-0000-4000-8000-000000000000', :u, :c, :s, DATE '2020-01-01', 1)"
      ),
      {"u": user.id, "c": other, "s": second},
    )
    await session.execute(text("SET LOCAL session_replication_role = origin"))

    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *args: Any) -> None:
        return None

    original = bookkeeping_jobs.AsyncSessionMaker
    bookkeeping_jobs.AsyncSessionMaker = SessionContext  # type: ignore[assignment]
    try:
      assert await bookkeeping_jobs.due_company_ids("2026-11-16") == [company, other]
    finally:
      bookkeeping_jobs.AsyncSessionMaker = original  # type: ignore[assignment]

  async def test_isolates_a_failing_company_so_the_rest_still_run(self, cron: Cron) -> None:
    cron.due = [C1, C2]
    cron.outcomes = [RuntimeError("database exploded"), ok(1)]
    summary = await bookkeeping_jobs.post_due_accruals()
    assert (summary.succeeded, summary.failed) == (1, 1)
    assert summary.failures == [{"index": 0, "error": "database exploded"}]
    assert cron.called == [C1, C2]

  async def test_hands_each_company_the_run_deadline_240_s_after_the_run_began(self, cron: Cron) -> None:
    cron.due = [C1]
    cron.outcomes = [ok(1)]
    before = time.time() * 1000
    await bookkeeping_jobs.post_due_accruals()
    deadline = cron.kwargs[0]["deadline"]
    assert deadline >= round(before) - 1 + 240_000
    assert deadline <= time.time() * 1000 + 240_000

  async def test_stops_starting_companies_at_the_deadline_and_reports_what_is_left(self, cron: Cron, monkeypatch: pytest.MonkeyPatch) -> None:
    cron.due = [C1, C2, UUID("00000000-0000-4000-8000-000000000003")]
    # The first company uses up the budget and leaves two of its own months.
    clock = {"now": None}
    monkeypatch.setattr(accruals_service, "now_ms", lambda: clock["now"] if clock["now"] is not None else time.time() * 1000)

    def use_up_the_budget(kwargs: dict[str, Any]) -> None:
      clock["now"] = kwargs["deadline"] + 1

    cron.on_post = use_up_the_budget
    cron.outcomes = [accruals_service.PostDueResult(posted=3, deferred=2)]
    summary = await bookkeeping_jobs.post_due_accruals()
    # Not started, so not posted and not marked as anything: still pending for the next run.
    assert cron.called == [C1]
    assert (summary.total, summary.succeeded, summary.failed, summary.not_reached, summary.months_deferred) == (3, 1, 0, 2, 2)
    assert summary.results == [{"companyId": str(C1), "posted": 3, "failed": 0, "skipped": 0}]

  async def test_first_cancels_the_drafts_killed_runs_left_in_every_company_before_posting(self, cron: Cron) -> None:
    cron.due = [C1]
    cron.outcomes = [ok(1)]
    cron.sweep = accruals_service.AbandonedDraftsResult(cancelled=2)
    summary = await bookkeeping_jobs.post_due_accruals()
    assert cron.order == ["sweep", "post"]
    # Called once for the run, not per company: it covers companies with no month due today.
    assert cron.sweeps == 1
    assert summary.abandoned_drafts_cancelled == 2

  async def test_posts_the_months_when_the_look_for_abandoned_drafts_fails(self, cron: Cron) -> None:
    cron.due = [C1]
    cron.outcomes = [ok(1)]
    cron.sweep = RuntimeError("statement timeout")
    summary = await bookkeeping_jobs.post_due_accruals()
    assert cron.called == [C1]
    assert (summary.succeeded, summary.abandoned_drafts_cancelled) == (1, 0)

  async def test_fails_the_run_when_the_due_query_fails(self, cron: Cron) -> None:
    # The route's 500: the actor raises, so the worker records the failed run.
    cron.due = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
      await bookkeeping_jobs.post_due_accruals()
    assert cron.called == []

  async def test_runs_daily_at_0515_utc_as_a_worker_actor_with_no_http_door(self) -> None:
    # Accounted's fifth case refused callers without CRON_SECRET. The cron has no HTTP endpoint any more (PLAN 4.5), so
    # what is left to pin is the schedule: Vercel's `15 5 * * *`, UTC.
    from api.worker import scheduler_middleware

    triggers = [t for f, t in scheduler_middleware.cron_triggers if f.__self__.actor_name == "bookkeeping.accruals_post_due"]
    assert len(triggers) == 1
    assert "hour='5'" in str(triggers[0])
    assert "minute='15'" in str(triggers[0])
    assert str(triggers[0].timezone) == "UTC"
