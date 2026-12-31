"""Port of src/app/api/extensions/invoice-inbox/sweep/cron/__tests__/route.test.ts (3): the inbox sweep, now the
`supplier_invoices.inbox_sweep` actor (jobs.run_inbox_sweep).

The cron secret case has no Fortknox counterpart (PLAN 4.5: crons are actors, there is no request to authenticate);
its counterpart asserts the actor is scheduled and takes no request, as the underlag-reconcile cron's did. A disabled
extension's 200 skip is with_cron_context's require_extension. The sweep itself is mocked, as the TS mocked
runInboxSweep.

The early ports under it (inbox_sweep.py, route_from_arkiv.py) have their own TS tests in purchasing.api.03; the
cases after the three are a smoke run of the real sweep against rows, so the actor's body is exercised once.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.common.cron_context import CronContext
from api.integrations.registry import extension_registry
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import inbox_sweep, jobs
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.worker import scheduler_middleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio


def ctx() -> CronContext:
  return CronContext(request_id="cron_test", log=get_logger("test"))


@pytest.fixture
def sweep_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  calls: list[Any] = []

  async def fake(session: AsyncSession) -> dict[str, Any]:
    calls.append(session)
    return {"flipped": 3}

  monkeypatch.setattr(inbox_sweep, "run_inbox_sweep", fake)
  return calls


async def test_the_cron_is_an_actor_on_its_schedule_with_no_request_to_authenticate() -> None:
  # The TS's 401 for a rejected cron secret: there is no secret and no request, the scheduler fires the actor.
  names = [f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers]
  assert names.count("supplier_invoices.inbox_sweep") == 1
  assert jobs.supplier_invoices_inbox_sweep.__wrapped__.__code__.co_argcount == 0


async def test_answers_skipped_when_the_extension_is_not_in_the_registry(sweep_calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
  # Disabled means no sweeping, and a skip (not a failure) for the schedule that fires it anyway.
  asked: list[str] = []
  monkeypatch.setattr(extension_registry, "get", asked.append)
  result = await jobs._run("cron.invoice_inbox_sweep", jobs.run_inbox_sweep, require_extension="invoice-inbox")
  assert result == {"skipped": True, "reason": "extension_disabled", "processed": 0}
  assert asked == ["invoice-inbox"]
  assert sweep_calls == []


async def test_the_actor_runs_behind_the_invoice_inbox_gate(monkeypatch: pytest.MonkeyPatch) -> None:
  runs: list[Any] = []

  async def fake(name: str, run: Any, **options: Any) -> None:
    runs.append((name, run, options))

  monkeypatch.setattr(jobs, "_run", fake)
  await jobs.supplier_invoices_inbox_sweep.__wrapped__()
  assert runs == [("cron.invoice_inbox_sweep", jobs.run_inbox_sweep, {"require_extension": "invoice-inbox"})]


async def test_runs_the_sweep_and_returns_its_summary_when_enabled(
  session: AsyncSession, sweep_calls: list[Any], monkeypatch: pytest.MonkeyPatch, cron_session: None
) -> None:
  asked: list[str] = []
  monkeypatch.setattr(extension_registry, "get", lambda ext_id: asked.append(ext_id) or {"id": ext_id})
  result = await jobs._run("cron.invoice_inbox_sweep", jobs.run_inbox_sweep, require_extension="invoice-inbox")
  assert asked == ["invoice-inbox"]
  assert sweep_calls == [session]
  assert result == {"data": {"flipped": 3}}


# ── The real sweep, once


async def _item(session: AsyncSession, item_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoice_inbox_items WHERE id = :id"), {"id": item_id})).mappings().one())


async def test_the_sweep_flips_only_stale_unread_processing_rows(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
  old = datetime.now(UTC) - timedelta(minutes=11)
  stale = await insert_inbox_item(session, company, user.id, status="processing", created_at=old)
  fresh = await insert_inbox_item(session, company, user.id, status="processing")
  # A caller PUT fields onto the row in the meantime: someone else's win.
  edited = await insert_inbox_item(session, company, user.id, status="processing", created_at=old, extracted_data='{"documentKind": "receipt"}')
  summary = await inbox_sweep.run_inbox_sweep(session)
  assert summary["flipped"] == 1
  row = await _item(session, stale)
  assert (row["status"], row["extracted_data"], row["extraction_skipped"]) == ("received", empty_result(), False)
  assert (await _item(session, fresh))["status"] == "processing"
  assert (await _item(session, edited))["status"] == "processing"


async def test_the_sweep_brings_routed_rows_of_hidden_companies_back_and_routes_stale_ones_for_visible_companies(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Nobody sees the Dokument section: a routed row comes back to Underlag, and nothing is routed.
  monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
  routed = await insert_inbox_item(session, company, user.id, status="received", routed_to_arkiv_at=datetime.now(UTC), routed_doc_type="agreement")
  summary = await inbox_sweep.run_inbox_sweep(session)
  assert summary["requeued"] >= 1
  assert summary["routed"] == 0
  row = await _item(session, routed)
  assert (row["routed_to_arkiv_at"], row["routed_doc_type"]) == (None, None)


async def test_the_sweep_routes_a_queue_row_whose_document_arkiv_typed_as_an_agreement(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Every company sees the Dokument section: nothing is requeued, and the agreement leaves Underlag for Arkiv.
  monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "*")
  document = await insert_document(session, company, user.id)
  await session.execute(text("UPDATE document_attachments SET doc_type = 'agreement', admission_state = 'admitted' WHERE id = :id"), {"id": document})
  item = await insert_inbox_item(session, company, user.id, document_id=document, source="email")
  # The inbox reader saw a bill in this one: it stays.
  billed = await insert_inbox_item(session, company, user.id, document_id=document, source="email", extracted_data='{"documentKind": "supplier_invoice"}')
  summary = await inbox_sweep.run_inbox_sweep(session)
  assert summary["requeued"] == 0
  assert summary["routed"] >= 1
  row = await _item(session, item)
  assert row["routed_to_arkiv_at"] is not None and row["routed_doc_type"] == "agreement"
  assert (await _item(session, billed))["routed_to_arkiv_at"] is None
