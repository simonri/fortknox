"""Ports of src/app/api/invoices/recurring/[id]/run/__tests__/route.test.ts (POST /invoices/recurring/{id}/run, 5
cases) and recurring/cron/__tests__/route.test.ts (the invoices.recurring actor, 14 cases) over real schedule rows. As
in the TS, executeRecurringSchedule is replaced by a recorder (answering a real invoice so last_invoice_id holds) and
the clock is pinned; what the TS read off the captured .update payloads is read back from the row. A few cases run
the real execute_recurring_schedule end to end (its own suite, recurring-schedule-service.test.ts, is invoicing.api.10's).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import jobs as invoice_jobs
from api.invoices import recurring_endpoints, recurring_schedule_service
from api.invoices.recurring_schedule_service import ExecuteResult, execute_recurring_schedule
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import FakeEmailService, RenderSpy, insert_customer, insert_invoice, upsert_settings
from api.tests.invoicing.test_recurring_routes import insert_schedule, schedule_row
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Executor:
  """The vi.fn() standing in for executeRecurringSchedule: records each call and answers `result` (or raises)."""

  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result: ExecuteResult | None = None
    self.error: Exception | None = None

  async def __call__(self, session: AsyncSession, schedule: dict[str, Any], today: Any = None, *, suppress_auto_send: bool = False) -> ExecuteResult:
    self.calls.append({"schedule": schedule, "suppress_auto_send": suppress_auto_send})
    if self.error is not None:
      raise self.error
    assert self.result is not None
    return self.result


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> Executor:
  fake = Executor()
  monkeypatch.setattr(recurring_endpoints, "execute_recurring_schedule", fake)
  monkeypatch.setattr(recurring_schedule_service, "execute_recurring_schedule", fake)
  return fake


async def spawned(session: AsyncSession, company: UUID, user: User, number: str = "F-1") -> ExecuteResult:
  invoice_id = await insert_invoice(session, company, user.id, status="draft", invoice_number=number)
  return ExecuteResult(invoice_id=str(invoice_id), invoice_number=number, auto_sent=False, warning=None)


# ── recurring/[id]/run/__tests__/route.test.ts ───────────────────────────────────────────────────────────────────


class TestRunNow:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", f"/invoices/recurring/{UUID(int=1)}/run")).status_code == 401

  async def test_returns_404_when_the_schedule_does_not_exist(self, client: httpx.AsyncClient, company: UUID, executor: Executor) -> None:
    res = await client.post(f"/invoices/recurring/{UUID(int=1)}/run")
    assert (res.status_code, res.json()) == (404, {"error": "Schedule not found", "type": "not_found"})
    assert executor.calls == []

  async def test_generates_an_invoice_and_returns_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    s = await insert_schedule(session, company, user, customer, generated_count=2)
    executor.result = await spawned(session, company, user, "F-9")
    res = await client.post(f"/invoices/recurring/{s}/run")
    assert res.status_code == 200
    assert res.json()["data"] == {"invoiceId": executor.result.invoice_id, "invoiceNumber": "F-9", "autoSent": False, "warning": None}
    assert len(executor.calls) == 1

  async def test_records_the_run_but_never_touches_next_run_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    s = await insert_schedule(session, company, user, customer, generated_count=0, next_run_date=date(2026, 8, 5))
    executor.result = await spawned(session, company, user)
    assert (await client.post(f"/invoices/recurring/{s}/run")).status_code == 200
    row = await schedule_row(session, s)
    assert (row["next_run_date"], row["generated_count"], str(row["last_invoice_id"])) == (date(2026, 8, 5), 1, executor.result.invoice_id)
    assert row["last_run_at"] is not None


class TestRunNowBillingPeriod:
  async def test_advances_period_start_while_leaving_next_run_date_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    s = await insert_schedule(
      session, company, user, customer, generated_count=0, interval_months=12, next_run_date=date(2026, 10, 1), period_start=date(2026, 10, 1), day_of_month=1
    )
    executor.result = await spawned(session, company, user)
    assert (await client.post(f"/invoices/recurring/{s}/run")).status_code == 200
    row = await schedule_row(session, s)
    assert (row["period_start"], row["next_run_date"]) == (date(2027, 10, 1), date(2026, 10, 1))


# ── recurring/cron/__tests__/route.test.ts ───────────────────────────────────────────────────────────────────────


class Sandbox:
  def __init__(self) -> None:
    self.calls: list[Any] = []
    self.value = False

  async def __call__(self, session: AsyncSession, company_id: Any) -> bool:
    self.calls.append(company_id)
    return self.value


@pytest.fixture
def cron(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, executor: Executor) -> Sandbox:
  """The job's sessions are the test session (each commit a no-op), the clock is 2026-07-06 08:30 UTC (10:30 in
  Stockholm) unless a case pins another, and the sandbox lookup is recorded."""

  @asynccontextmanager
  async def session_maker() -> AsyncIterator[AsyncSession]:
    yield session

  async def no_op(*_args: Any, **_kwargs: Any) -> None:
    return None

  monkeypatch.setattr(invoice_jobs, "AsyncSessionMaker", session_maker)
  monkeypatch.setattr(invoice_jobs, "set_session_context", no_op)
  monkeypatch.setattr(session, "commit", no_op)
  pin(monkeypatch, "2026-07-06T08:30:00")
  sandbox = Sandbox()
  monkeypatch.setattr(onboarding_service, "is_sandbox_company", sandbox)
  return sandbox


def pin(monkeypatch: pytest.MonkeyPatch, instant: str) -> None:
  monkeypatch.setattr(invoice_jobs, "now_utc", lambda: datetime.fromisoformat(instant).replace(tzinfo=UTC))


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


@pytest.mark.usefixtures("cron")
class TestRecurringCronBillingPeriod:
  async def test_advances_period_start_by_one_interval_after_a_successful_run(
    self, session: AsyncSession, company: UUID, user: User, executor: Executor
  ) -> None:
    s = await make_schedule(session, company, user, interval_months=3, period_start=date(2026, 7, 1))
    executor.result = await spawned(session, company, user)
    assert (await invoice_jobs.run_recurring_invoices()).succeeded == 1
    assert (await schedule_row(session, s))["period_start"] == date(2026, 10, 1)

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
  async def test_spawns_a_numbered_draft_with_per_line_vat_and_resolved_placeholders(self, session: AsyncSession, company: UUID, user: User) -> None:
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
    assert result.invoice_number
    invoice = (await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": UUID(result.invoice_id)})).mappings().one()
    # 1.5 * 333.33 = 499.995 (a double, kept unrounded as the TS wrote it); VAT 124.99875 -> 125.00 and 12.00; vat_rate
    # null for mixed rates.
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"], invoice["vat_rate"]) == (Decimal("599.995"), Decimal("137"), Decimal("736.995"), None)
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
    )
    await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
    customer = await insert_customer(session, company, user.id, "Kund AB", email="kund@test.se", customer_type="swedish_business", country="SE")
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
