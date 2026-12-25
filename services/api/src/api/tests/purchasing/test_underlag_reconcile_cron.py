"""Port of src/app/api/extensions/invoice-inbox/underlag-reconcile/cron/__tests__/route.test.ts (3): the daily
underlag reconcile, now the `supplier_invoices.underlag_reconcile` actor (run_underlag_reconcile).

The cron secret case has no Fortknox counterpart (PLAN 4.5: crons are actors, there is no request to authenticate);
its counterpart asserts the actor is scheduled and takes no request. A disabled extension's 200 skip is
with_cron_context's require_extension. The reconcile itself (banking's reconcile_stranded_inbox_underlag) is mocked, as the TS mocked it.

Also the pg_cron job update_overdue_supplier_invoices, ported with the purchasing jobs (no TS test of its own in this
chunk): the flip, the inverse and the rows it leaves alone."""

from datetime import date, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.common.cron_context import CronContext
from api.integrations.registry import extension_registry
from api.models.user import User
from api.supplier_invoices import jobs
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.worker import scheduler_middleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

SUMMARY = {
  "execute": True,
  "scanned": 4,
  "truncated": False,
  "strandedOnBooked": 3,
  "repaired": 2,
  "alreadyAnchored": 0,
  "stillUnlinked": 0,
  "unlinkedLocked": 0,
  "deferred": 0,
  "anchoredElsewhere": 1,
  "companiesTouched": 1,
  "historyAppended": 2,
  "failures": 0,
  "skippedResetArchives": 0,
}


@pytest.fixture
def reconcile_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def fake(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    calls.append(kwargs)
    return SUMMARY

  monkeypatch.setattr(jobs, "reconcile_stranded_inbox_underlag", fake)
  return calls


def ctx() -> CronContext:
  return CronContext(request_id="cron_test", log=get_logger("test"))


async def test_the_cron_is_an_actor_on_its_schedule_with_no_request_to_authenticate() -> None:
  # The TS's 401 for a rejected cron secret: there is no secret and no request, the scheduler fires the actor.
  names = [f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers]
  assert names.count("supplier_invoices.underlag_reconcile") == 1
  assert jobs.supplier_invoices_underlag_reconcile.__wrapped__.__code__.co_argcount == 0


async def test_answers_skipped_when_the_extension_is_not_in_the_registry(reconcile_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
  # Disabled means no reconciling, and a skip (not a failure) for the schedule that fires it anyway.
  asked: list[str] = []
  monkeypatch.setattr(extension_registry, "get", asked.append)
  result = await jobs._run("cron.invoice_inbox_underlag_reconcile", jobs.run_underlag_reconcile, require_extension="invoice-inbox")
  assert result == {"skipped": True, "reason": "extension_disabled", "processed": 0}
  assert asked == ["invoice-inbox"]
  assert reconcile_calls == []


async def test_the_actor_runs_behind_the_invoice_inbox_gate(monkeypatch: pytest.MonkeyPatch) -> None:
  runs: list[Any] = []

  async def fake(name: str, run: Any, **options: Any) -> None:
    runs.append((name, run, options))

  monkeypatch.setattr(jobs, "_run", fake)
  await jobs.supplier_invoices_underlag_reconcile.__wrapped__()
  assert runs == [("cron.invoice_inbox_underlag_reconcile", jobs.run_underlag_reconcile, {"require_extension": "invoice-inbox"})]


async def test_runs_the_reconciliation_in_execute_mode_and_returns_its_summary_when_enabled(
  reconcile_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, cron_session: None
) -> None:
  asked: list[str] = []
  monkeypatch.setattr(extension_registry, "get", lambda ext_id: asked.append(ext_id) or {"id": ext_id})
  result = await jobs._run("cron.invoice_inbox_underlag_reconcile", jobs.run_underlag_reconcile, require_extension="invoice-inbox")
  assert asked == ["invoice-inbox"]
  assert len(reconcile_calls) == 1
  assert reconcile_calls[0]["execute"] is True
  assert reconcile_calls[0]["actor_id"] == "cron.invoice_inbox_underlag_reconcile"
  assert result == {"data": SUMMARY}


# ── update_overdue_supplier_invoices ───────────────────────────────────────────────────────────────────────────────


async def _status(session: AsyncSession, invoice_id: UUID) -> str:
  return (await session.execute(text("SELECT status FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()


async def test_update_overdue_flips_open_past_due_invoices_and_leaves_settled_and_not_yet_due(session: AsyncSession, company: UUID, user: User) -> None:
  past = date.today() - timedelta(days=3)
  due = await insert_supplier_invoice(session, company, user.id, due_date=past)
  approved = await insert_supplier_invoice(session, company, user.id, status="approved", due_date=past)
  settled = await insert_supplier_invoice(session, company, user.id, due_date=past, remaining_amount=0.004)
  future = await insert_supplier_invoice(session, company, user.id, due_date=date.today())
  await jobs.update_overdue_supplier_invoices(session)
  assert [await _status(session, i) for i in (due, approved, settled, future)] == ["overdue", "overdue", "registered", "registered"]


async def test_update_overdue_unflips_an_overdue_invoice_whose_due_date_moved_forward(session: AsyncSession, company: UUID, user: User) -> None:
  later = date.today() + timedelta(days=10)
  registered = await insert_supplier_invoice(session, company, user.id, status="overdue", due_date=later)
  approved = await insert_supplier_invoice(session, company, user.id, status="overdue", due_date=later)
  await session.execute(text("UPDATE supplier_invoices SET approved_at = '2026-01-01T00:00:00Z' WHERE id = :id"), {"id": approved})
  await jobs.update_overdue_supplier_invoices(session)
  assert await _status(session, registered) == "registered"
  assert await _status(session, approved) == "approved"
