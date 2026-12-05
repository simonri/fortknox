"""Ports of src/lib/events/__tests__/bus.test.ts, src/lib/events/handlers/__tests__/event-log-handler.test.ts,
document-read-handler.test.ts and src/app/api/events/cleanup/cron/__tests__/route.test.ts.

The TS mocked the service client; here event_log rows are written to the real table in the test's transaction, and a
failing insert is simulated by replacing `insert_event_log_rows`.
"""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.common.db.postgres import create_async_engine
from api.documents import service as documents_service
from api.events import bus as bus_module
from api.events import repository as events_repository
from api.events import retention
from api.events import service as events_service
from api.events.bus import EventBus
from api.events.handlers import event_log
from api.events.handlers.document_read import register_document_read_handler
from api.events.types import (
  EVENT_PAYLOADS,
  CustomerCreated,
  DocumentUploaded,
  InvoiceCreated,
  JournalEntryCommitted,
  JournalEntryDrafted,
  JournalEntryReversed,
  McpToolCalled,
  PeriodLocked,
  ReconciliationMatched,
  SalaryRunCreated,
  TransactionSynced,
  event,
)
from api.tests.events.conftest import Tenant, capture_log
from api.tests.fixtures.scratch import scratch_database
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

FAKE_ENTRY = {"id": "e1"}


def committed() -> Any:
  return event(JournalEntryCommitted(entry=FAKE_ENTRY, user_id="u1", company_id="company-1"))


def drafted() -> Any:
  return event(JournalEntryDrafted(entry=FAKE_ENTRY, user_id="u1", company_id="company-1"))


class Spy:
  def __init__(self, error: Exception | None = None) -> None:
    self.calls: list[Any] = []
    self.error = error

  async def __call__(self, payload: Any, session: Any) -> None:
    self.calls.append(payload)
    if self.error:
      raise self.error


class TestEventBus:
  def test_on_subscribes_a_handler_and_returns_an_unsubscribe_function(self) -> None:
    assert callable(EventBus().on("journal_entry.drafted", Spy()))

  @pytest.mark.asyncio
  async def test_emit_calls_all_handlers_for_that_event_type(self) -> None:
    bus, h1, h2 = EventBus(), Spy(), Spy()
    bus.on("journal_entry.committed", h1)
    bus.on("journal_entry.committed", h2)
    await bus.emit(committed(), session=None)
    expected = {"entry": FAKE_ENTRY, "userId": "u1", "companyId": "company-1"}
    assert [p.to_wire() for p in h1.calls] == [expected]
    assert [p.to_wire() for p in h2.calls] == [expected]

  @pytest.mark.asyncio
  async def test_a_failing_handler_does_not_crash_others(self, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = capture_log(monkeypatch, bus_module)
    bus, failing, good = EventBus(), Spy(RuntimeError("boom")), Spy()
    bus.on("journal_entry.committed", failing)
    bus.on("journal_entry.committed", good)
    await bus.emit(committed(), session=None)
    assert failing.calls and good.calls
    [record] = logs.at("error")
    assert record["msg"] == "handler failed"
    assert (record["eventType"], record["companyId"], record["userId"]) == ("journal_entry.committed", "company-1", "u1")

  @pytest.mark.asyncio
  async def test_a_failing_handler_is_logged_as_an_error_with_the_event_type_and_the_handler_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = capture_log(monkeypatch, bus_module)
    bus = EventBus()
    bus.on("journal_entry.committed", Spy(RuntimeError("boom")), consumer_id="attest-notify")
    await bus.emit(committed(), session=None)
    [record] = logs.at("error")
    assert (record["msg"], record["eventType"], record["handler"], record["companyId"]) == (
      "handler failed",
      "journal_entry.committed",
      "attest-notify",
      "company-1",
    )

  @pytest.mark.asyncio
  async def test_a_handler_that_raises_before_awaiting_neither_reaches_the_emitter_nor_skips_the_handlers_after_it(
    self, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, bus_module)

    def throwing(payload: Any, session: Any) -> None:
      raise RuntimeError("sync boom")

    after = Spy()
    bus = EventBus()
    bus.on("journal_entry.committed", throwing, consumer_id="sync-consumer")
    bus.on("journal_entry.committed", after)
    assert await bus.emit(committed(), session=None) is None
    assert len(after.calls) == 1
    [record] = logs.at("error")
    assert (record["msg"], record["eventType"], record["handler"]) == ("handler failed", "journal_entry.committed", "sync-consumer")

  @pytest.mark.asyncio
  async def test_a_failing_handler_does_not_abort_the_emitters_transaction(self, session: AsyncSession) -> None:
    async def bad_sql(payload: Any, s: AsyncSession) -> None:
      await s.execute(text("SELECT 1/0"))

    bus = EventBus()
    bus.on("journal_entry.committed", bad_sql)
    await bus.emit(committed(), session=session)
    assert (await session.execute(text("SELECT 1"))).scalar() == 1

  @pytest.mark.asyncio
  async def test_emit_with_no_handlers_is_a_no_op(self) -> None:
    await EventBus().emit(drafted(), session=None)

  @pytest.mark.asyncio
  async def test_unsubscribe_removes_the_handler(self) -> None:
    bus, handler = EventBus(), Spy()
    unsubscribe = bus.on("journal_entry.committed", handler)
    unsubscribe()
    await bus.emit(committed(), session=None)
    assert handler.calls == []

  @pytest.mark.asyncio
  async def test_clear_removes_all_handlers(self) -> None:
    bus, h1, h2 = EventBus(), Spy(), Spy()
    bus.on("journal_entry.committed", h1)
    bus.on("journal_entry.drafted", h2)
    bus.clear()
    await bus.emit(committed(), session=None)
    await bus.emit(drafted(), session=None)
    assert h1.calls == [] and h2.calls == []

  @pytest.mark.asyncio
  async def test_handlers_for_different_event_types_do_not_interfere(self) -> None:
    bus, c, d = EventBus(), Spy(), Spy()
    bus.on("journal_entry.committed", c)
    bus.on("journal_entry.drafted", d)
    await bus.emit(committed(), session=None)
    assert len(c.calls) == 1 and d.calls == []

  @pytest.mark.asyncio
  async def test_async_handlers_are_enqueued_with_the_wire_payload(self, job_queue_manager: Any) -> None:
    bus, handler = EventBus(), Spy()
    bus.on("journal_entry.committed", handler, run_async=True)
    await bus.emit(committed(), session=None)
    assert handler.calls == []
    [(actor, args, _kwargs, _delay)] = job_queue_manager._enqueued_jobs
    assert actor == "events.run_handler"
    assert args[1:] == ("journal_entry.committed", {"entry": FAKE_ENTRY, "userId": "u1", "companyId": "company-1"})
    assert bus.handler_by_key(args[0]) is handler


# ── event_log handler ────────────────────────────────────────────────────────────────────────────────────────────


async def rows(session: AsyncSession, company_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT * FROM event_log WHERE company_id = :c ORDER BY sequence"), {"c": company_id})).all()


@pytest.fixture
def log_bus() -> EventBus:
  bus = EventBus()
  event_log.register_event_log_handler(bus)
  return bus


class FailingInsert:
  """`insert_event_log_rows` answering with queued errors (None: the real insert)."""

  def __init__(self, *errors: Exception | None) -> None:
    self.errors = list(errors)
    self.calls: list[list[dict[str, Any]]] = []
    self.real = event_log.insert_event_log_rows

  async def __call__(self, session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    self.calls.append(rows)
    error = self.errors.pop(0) if len(self.errors) > 1 else (self.errors[0] if self.errors else None)
    if error is not None:
      raise error
    await self.real(session, rows)


def network_error() -> DBAPIError:
  return DBAPIError("INSERT INTO event_log", {}, ConnectionResetError("connection was closed"), connection_invalidated=True)


def constraint_error() -> DBAPIError:
  return DBAPIError("INSERT INTO event_log", {}, Exception('duplicate key value violates unique constraint "event_log_pkey"'))


class TestEventLogHandler:
  @pytest.mark.asyncio
  async def test_persists_invoice_created_with_the_entity_id(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    invoice_id = str(uuid4())
    await log_bus.emit(
      event(InvoiceCreated(invoice={"id": invoice_id, "total": 125}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session
    )
    [row] = await rows(session, tenant.company_id)
    assert (row.user_id, row.company_id, row.event_type, str(row.entity_id)) == (tenant.user_id, tenant.company_id, "invoice.created", invoice_id)
    # userId and companyId have their own columns.
    assert "userId" not in row.data and "companyId" not in row.data
    assert row.data == {"invoice": {"id": invoice_id, "total": 125}}

  @pytest.mark.asyncio
  async def test_persists_customer_created(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    customer_id = str(uuid4())
    await log_bus.emit(event(CustomerCreated(customer={"id": customer_id}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    [row] = await rows(session, tenant.company_id)
    assert (row.event_type, str(row.entity_id)) == ("customer.created", customer_id)

  @pytest.mark.asyncio
  async def test_batch_inserts_transaction_synced_as_individual_rows(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    ids = [str(uuid4()) for _ in range(3)]
    spy = FailingInsert()
    event_log_insert = event_log.insert_event_log_rows
    event_log.insert_event_log_rows = spy  # type: ignore[assignment]
    try:
      await log_bus.emit(
        event(TransactionSynced(transactions=[{"id": i} for i in ids], user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session
      )
    finally:
      event_log.insert_event_log_rows = event_log_insert  # type: ignore[assignment]
    assert len(spy.calls) == 1
    stored = await rows(session, tenant.company_id)
    assert [(r.event_type, str(r.entity_id)) for r in stored] == [("transaction.synced", i) for i in ids]
    assert stored[0].data == {"transaction": {"id": ids[0]}}

  @pytest.mark.asyncio
  async def test_does_not_persist_journal_entry_drafted(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    await log_bus.emit(event(JournalEntryDrafted(entry={}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    assert await rows(session, tenant.company_id) == []

  @pytest.mark.asyncio
  async def test_does_not_throw_when_persistence_fails(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch) -> None:
    failing = FailingInsert(constraint_error())
    monkeypatch.setattr(event_log, "insert_event_log_rows", failing)
    await log_bus.emit(event(CustomerCreated(customer={"id": str(uuid4())}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    assert len(failing.calls) == 1

  @pytest.mark.asyncio
  async def test_retries_once_on_a_network_class_error_then_succeeds(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, event_log)
    failing = FailingInsert(network_error(), None)
    monkeypatch.setattr(event_log, "insert_event_log_rows", failing)
    monkeypatch.setattr(event_log, "RETRY_DELAY_S", 0)
    customer_id = str(uuid4())
    await log_bus.emit(event(CustomerCreated(customer={"id": customer_id}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    assert len(failing.calls) == 2
    assert (failing.calls[1][0]["event_type"], failing.calls[1][0]["entity_id"]) == ("customer.created", customer_id)
    assert logs.at("warn") == [] and logs.at("error") == []

  @pytest.mark.asyncio
  async def test_does_not_retry_non_network_insert_errors(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, event_log)
    failing = FailingInsert(constraint_error())
    monkeypatch.setattr(event_log, "insert_event_log_rows", failing)
    await log_bus.emit(event(CustomerCreated(customer={"id": str(uuid4())}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    assert len(failing.calls) == 1
    assert len(logs.at("error")) == 1

  @pytest.mark.asyncio
  async def test_logs_telemetry_persistence_failure_at_warn_after_the_retry_also_fails(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, event_log)
    failing = FailingInsert(network_error())
    monkeypatch.setattr(event_log, "insert_event_log_rows", failing)
    monkeypatch.setattr(event_log, "RETRY_DELAY_S", 0)
    payload = McpToolCalled.model_construct(tool="gnubok_list_accounts", user_id=str(tenant.user_id), company_id=str(tenant.company_id))
    await log_bus.emit(event(payload), session=session)
    assert len(failing.calls) == 2
    assert len(logs.at("warn")) == 1 and logs.at("error") == []

  @pytest.mark.asyncio
  async def test_keeps_business_event_persistence_failure_at_error_after_the_retry_also_fails(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, event_log)
    failing = FailingInsert(network_error())
    monkeypatch.setattr(event_log, "insert_event_log_rows", failing)
    monkeypatch.setattr(event_log, "RETRY_DELAY_S", 0)
    await log_bus.emit(event(InvoiceCreated(invoice={"id": str(uuid4())}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    assert len(failing.calls) == 2
    assert len(logs.at("error")) == 1 and logs.at("warn") == []

  @pytest.mark.asyncio
  async def test_persists_period_locked_with_the_period_entity_id(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    period_id = str(uuid4())
    await log_bus.emit(event(PeriodLocked(period={"id": period_id}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    [row] = await rows(session, tenant.company_id)
    assert (row.event_type, str(row.entity_id), row.company_id) == ("period.locked", period_id, tenant.company_id)

  @pytest.mark.asyncio
  async def test_skips_insert_when_company_id_is_missing(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    spy = FailingInsert()
    monkeypatch.setattr(event_log, "insert_event_log_rows", spy)
    # A deliberate bypass of validation, as the TS `as never`, simulating a caller that forgot companyId.
    await log_bus.emit(event(CustomerCreated.model_construct(customer={"id": str(uuid4())}, user_id=str(tenant.user_id))), session=session)
    assert spy.calls == []

  @pytest.mark.asyncio
  async def test_skips_batch_insert_when_company_id_is_missing(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    spy = FailingInsert()
    monkeypatch.setattr(event_log, "insert_event_log_rows", spy)
    await log_bus.emit(event(TransactionSynced.model_construct(transactions=[{"id": str(uuid4())}], user_id=str(tenant.user_id))), session=session)
    assert spy.calls == []

  @pytest.mark.asyncio
  async def test_records_a_payroll_event_under_its_salary_run_id(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    salary_run_id = "4b8f1f9e-2c3d-4e5f-8a9b-0c1d2e3f4a5b"
    await log_bus.emit(
      event(SalaryRunCreated(salary_run_id=salary_run_id, period_year=2026, period_month=10, user_id=str(tenant.user_id), company_id=str(tenant.company_id))),
      session=session,
    )
    [row] = await rows(session, tenant.company_id)
    assert (row.event_type, str(row.entity_id)) == ("salary_run.created", salary_run_id)

  @pytest.mark.asyncio
  async def test_records_a_question_list_event_under_its_question_id_with_the_state_and_without_the_actor(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus
  ) -> None:
    question_id = "e0000000-0000-4000-8000-000000000001"
    state = {"questionId": question_id, "status": "closed", "closeReason": "dont_know", "answeredVia": "app", "answeredAt": "2026-11-19T09:00:00.000Z"}
    payload = EVENT_PAYLOADS["company_question.closed"].model_validate({**state, "userId": str(tenant.user_id), "companyId": str(tenant.company_id)})
    await log_bus.emit(event(payload), session=session)
    [row] = await rows(session, tenant.company_id)
    assert (row.user_id, row.company_id, row.event_type, str(row.entity_id)) == (tenant.user_id, tenant.company_id, "company_question.closed", question_id)
    assert row.data == state

  @pytest.mark.asyncio
  async def test_persists_an_event_whose_flat_id_is_not_a_uuid_with_a_null_entity_id(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    await log_bus.emit(
      event(
        ReconciliationMatched(
          account_key="bank:1930",
          external_id="skv-row-17",
          journal_entry_id="je-1",
          method="manual",
          user_id=str(tenant.user_id),
          company_id=str(tenant.company_id),
        )
      ),
      session=session,
    )
    [row] = await rows(session, tenant.company_id)
    assert (row.event_type, row.entity_id) == ("reconciliation.matched", None)

  @pytest.mark.asyncio
  async def test_writes_journal_entry_committed_idempotently_on_its_natural_key(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    entry_id = str(uuid4())
    # The engine's own write of the row (same natural key) makes the bus write a no-op; an entry posted another way
    # still gets its row.
    await session.execute(
      text(
        "INSERT INTO event_log (user_id, company_id, event_type, entity_id, data, dedupe_key) VALUES (:u, :c, 'journal_entry.committed', :e, '{}'::jsonb, :k)"
      ),
      {"u": tenant.user_id, "c": tenant.company_id, "e": entry_id, "k": f"journal_entry.committed:{entry_id}"},
    )
    other_id = str(uuid4())
    for entity in (entry_id, other_id):
      await log_bus.emit(event(JournalEntryCommitted(entry={"id": entity}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    stored = await rows(session, tenant.company_id)
    assert [(str(r.entity_id), r.dedupe_key, r.data) for r in stored] == [
      (entry_id, f"journal_entry.committed:{entry_id}", {}),
      (other_id, f"journal_entry.committed:{other_id}", {"entry": {"id": other_id}}),
    ]

  @pytest.mark.asyncio
  async def test_retries_the_idempotent_write_once_on_a_network_class_failure(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, event_log)
    failing = FailingInsert(network_error(), None)
    monkeypatch.setattr(event_log, "insert_event_log_rows", failing)
    monkeypatch.setattr(event_log, "RETRY_DELAY_S", 0)
    entry_id = str(uuid4())
    await log_bus.emit(event(JournalEntryCommitted(entry={"id": entry_id}, user_id=str(tenant.user_id), company_id=str(tenant.company_id))), session=session)
    assert [call[0]["dedupe_key"] for call in failing.calls] == [f"journal_entry.committed:{entry_id}"] * 2
    assert logs.at("error") == []
    assert len(await rows(session, tenant.company_id)) == 1

  @pytest.mark.asyncio
  async def test_writes_other_journal_events_with_a_plain_insert_and_no_dedupe_key(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus) -> None:
    await log_bus.emit(
      event(
        JournalEntryReversed(
          original_entry={"id": str(uuid4())}, reversal_entry={"id": str(uuid4())}, user_id=str(tenant.user_id), company_id=str(tenant.company_id)
        )
      ),
      session=session,
    )
    [row] = await rows(session, tenant.company_id)
    assert (row.event_type, row.dedupe_key) == ("journal_entry.reversed", None)

  def test_extract_entity_id_prefers_entities_then_flat_ids_then_corrected_and_reversal(self) -> None:
    c, d, x = (str(uuid4()) for _ in range(3))
    assert event_log.extract_entity_id({"entry": {"id": "a"}, "connectionId": c}) == "a"
    assert event_log.extract_entity_id({"entry": {"id": 7}, "invoice": {"id": "i"}}) == "i"
    assert event_log.extract_entity_id({"dimensionValue": {"id": "dv"}}) == "dv"
    assert event_log.extract_entity_id({"connectionId": c, "invoiceId": d}) == c
    assert event_log.extract_entity_id({"articleId": x}) == x
    assert event_log.extract_entity_id({"questionId": x.upper()}) == x.upper()
    # entity_id is a uuid column: a flat id that is not one is skipped (a trailing newline too, as the JS regex).
    assert event_log.extract_entity_id({"connectionId": "c", "invoiceId": d}) == d
    assert event_log.extract_entity_id({"externalId": f"{x}\n"}) is None
    assert event_log.extract_entity_id({"original": {"id": "o"}, "corrected": {"id": "k"}}) == "k"
    assert event_log.extract_entity_id({"originalEntry": {"id": "o"}, "reversalEntry": {"id": "r"}}) == "r"
    assert event_log.extract_entity_id({"tool": "x"}) is None


class TestEventLogPublicCatalogueCoverage:
  """GET /events is how a receiver that missed a webhook catches up, so every event the public catalogue can push must
  also be pollable."""

  def test_lists_every_public_webhook_event_as_persisted(self) -> None:
    assert [t for t in PUBLIC_WEBHOOK_EVENTS if t not in event_log.PERSISTED_EVENT_TYPES] == []

  def test_subscribes_every_persisted_type(self) -> None:
    assert [t for t in event_log.PERSISTED_EVENT_TYPES if t not in EVENT_PAYLOADS] == []
    bus = EventBus()
    event_log.register_event_log_handler(bus)
    assert [t for t in event_log.PERSISTED_EVENT_TYPES if not bus.handlers_for(t)] == []

  @pytest.mark.asyncio
  @pytest.mark.parametrize("event_type", PUBLIC_WEBHOOK_EVENTS)
  async def test_writes_each_public_event_to_event_log_when_it_is_emitted(
    self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, event_type: str
  ) -> None:
    # The minimal payload every variant shares; entity extraction tolerates the missing entity (entity_id is then null).
    payload = EVENT_PAYLOADS[event_type].model_construct(user_id=str(tenant.user_id), company_id=str(tenant.company_id))
    await log_bus.emit(event(payload), session=session)
    [row] = await rows(session, tenant.company_id)
    assert (row.event_type, row.company_id, row.user_id) == (event_type, tenant.company_id, tenant.user_id)


# ── document read handler ────────────────────────────────────────────────────────────────────────────────────────


class FakeQueue:
  def __init__(self, error: Exception | None = None) -> None:
    self.calls: list[tuple[Any, str, str, str]] = []
    self.error = error

  async def __call__(self, session: Any, company_id: str, document_id: str, kind: str) -> bool:
    self.calls.append((session, company_id, document_id, kind))
    if self.error:
      raise self.error
    return True


def _reader(mime: str | None) -> str | None:
  # documents.readerForMime's structured archive rule (STRUCTURED_MIME_TYPES), enough for this handler's branch.
  return "structured" if mime in ("application/xml", "text/xml", "application/json") else "pdf_text"


@pytest.fixture
def read_bus(monkeypatch: pytest.MonkeyPatch) -> tuple[EventBus, FakeQueue]:
  queue = FakeQueue()
  monkeypatch.setattr(documents_service, "enqueue_document_job", queue)
  monkeypatch.setattr(documents_service, "reader_for_mime", _reader)
  bus = EventBus()
  register_document_read_handler(bus)
  return bus, queue


async def upload(bus: EventBus, document_company_id: str | None, mime_type: str | None = "application/pdf", session: Any = None) -> None:
  await bus.emit(
    event(DocumentUploaded(document={"id": "doc-1", "company_id": document_company_id, "mime_type": mime_type}, user_id="user-1", company_id="co-1")),
    session=session,
  )


class TestDocumentReadHandler:
  @pytest.mark.asyncio
  async def test_queues_a_read_job_falling_back_to_the_event_company(self, read_bus: tuple[EventBus, FakeQueue]) -> None:
    bus, queue = read_bus
    await upload(bus, "co-2")
    assert queue.calls[-1][1:] == ("co-2", "doc-1", "read")
    await upload(bus, None)
    assert queue.calls[-1][1:] == ("co-1", "doc-1", "read")

  @pytest.mark.asyncio
  async def test_queues_nothing_for_a_structured_archive(self, read_bus: tuple[EventBus, FakeQueue]) -> None:
    bus, queue = read_bus
    await upload(bus, "co-1", "application/json")
    await upload(bus, "co-1", "application/xml")
    assert queue.calls == []
    await upload(bus, "co-1", "image/heic")
    await upload(bus, "co-1", None)
    assert len(queue.calls) == 2

  @pytest.mark.asyncio
  async def test_never_fails_the_upload_when_queueing_fails_and_the_failure_reaches_the_bus_as_an_error(
    self, read_bus: tuple[EventBus, FakeQueue], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logs = capture_log(monkeypatch, bus_module)
    bus, queue = read_bus
    queue.error = RuntimeError("database unavailable")
    assert await upload(bus, "co-1") is None
    # The subscription is named after its consumer (Accounted named a bare registerDocumentReadHandler subscription
    # after the function, enqueueDocumentRead).
    [record] = logs.at("error")
    assert (record["msg"], record["eventType"], record["handler"]) == ("handler failed", "document.uploaded", "document-read")


# ── event cleanup cron ───────────────────────────────────────────────────────────────────────────────────────────
#
# The TS mocked the service client's rpc and delete chains. Here remove_event_personal_details and
# rollup_agent_telemetry (api.events.retention, tested on their own in test_retention.py) are replaced per test, the
# telemetry deletes run on real event_log rows, and a session proxy records the order of the calls.

REMOVE = "remove_event_personal_details"
ROLLUP = "rollup_agent_telemetry"


async def insert_event(session: AsyncSession, tenant: Tenant, event_type: str, days_ago: float, now: datetime) -> None:
  await session.execute(
    text("INSERT INTO event_log (user_id, company_id, event_type, data, created_at) VALUES (:u, :c, :t, '{}'::jsonb, :at)"),
    {"u": tenant.user_id, "c": tenant.company_id, "t": event_type, "at": now - timedelta(days=days_ago)},
  )


class Clock:
  def __init__(self) -> None:
    self.now = 1000.0

  def __call__(self) -> float:
    return self.now


class Cleanup:
  """The cleanup's collaborators: queued RPC results (an int, or an exception to raise), the delete hooks, the clock
  and the timeline of calls."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.timeline: list[str] = []
    self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
    self.remove_results: list[int | Exception] = []
    self.rollup_results: list[int | Exception] = []
    self.delete_errors: list[Exception | None] = []
    self.delete_params: list[dict[str, Any]] = []
    self.on_rpc: dict[str, Any] = {}
    self.on_delete: Any = None
    self.clock = Clock()
    self.committed: list[str] = []
    """The call each commit ended, in order (the run's commit stands in for the actor's session.commit)."""
    cleanup = self

    async def remove(session: Any, *, p_limit: int) -> int:
      return cleanup._rpc(REMOVE, {"p_limit": p_limit}, cleanup.remove_results)

    async def rollup(session: Any, *, p_since: datetime, p_max_days: int) -> int:
      return cleanup._rpc(ROLLUP, {"p_since": p_since, "p_max_days": p_max_days}, cleanup.rollup_results)

    monkeypatch.setattr(retention, "remove_event_personal_details", remove)
    monkeypatch.setattr(retention, "rollup_agent_telemetry", rollup)

  def _rpc(self, name: str, args: dict[str, Any], results: list[int | Exception]) -> int:
    self.timeline.append(name)
    self.rpc_calls.append((name, args))
    hook = self.on_rpc.get(name)
    if hook is not None:
      hook()
    result = results.pop(0) if results else 0
    if isinstance(result, Exception):
      raise result
    return result

  async def execute(self, statement: Any, params: Any = None) -> Any:
    if statement is events_service._DELETE_TELEMETRY:
      self.timeline.append("delete")
      self.delete_params.append(params)
      if self.on_delete is not None:
        self.on_delete()
      error = self.delete_errors.pop(0) if self.delete_errors else None
      if error is not None:
        raise error
    return await self.session.execute(statement, params)

  def begin_nested(self) -> Any:
    return self.session.begin_nested()

  def calls_to(self, name: str) -> list[dict[str, Any]]:
    return [args for n, args in self.rpc_calls if n == name]

  async def commit(self) -> None:
    self.committed.append(self.timeline[-1])

  async def run(self, now: datetime | None = None) -> events_service.CleanupResult:
    current = now or datetime.now(UTC)
    return await events_service.cleanup_event_log(
      self,  # type: ignore[arg-type]
      structlog.get_logger("test"),
      commit=self.commit,
      now=lambda: current,
      clock=self.clock,
    )


@pytest.fixture
def cleanup(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Cleanup:
  return Cleanup(session, monkeypatch)


def days_before(now: datetime, moment: datetime) -> float:
  return (now - moment).total_seconds() / 86_400


class TestEventLogCleanup:
  @pytest.mark.asyncio
  async def test_rolls_up_then_deletes_mcp_and_agent_telemetry_past_180_days_and_nothing_else(
    self, session: AsyncSession, tenant: Tenant, cleanup: Cleanup
  ) -> None:
    now = datetime.now(UTC)
    for event_type, days in (
      ("mcp.tool_called", 181),  # deleted
      ("mcp.tool_called", 190),  # deleted
      ("mcp.tool_called", 179),  # kept: inside 180 days
      ("agent.feedback", 200),  # deleted
      ("invoice.created", 400),  # kept: business events are never deleted
      ("mcp_other", 400),  # kept: inside the index range, outside the prefix
    ):
      await insert_event(session, tenant, event_type, days, now)
    cleanup.rollup_results = [1, 0]

    result = await cleanup.run(now)

    assert (result.removed_personal_details, result.deleted_telemetry, result.rolled_up_days, result.deferred, result.failure) == (0, 3, 1, [], None)
    assert cleanup.timeline == [REMOVE, ROLLUP, ROLLUP, "delete", "delete"]
    rollup = cleanup.calls_to(ROLLUP)[0]
    assert rollup["p_max_days"] == 1
    assert round(days_before(now, rollup["p_since"])) == 181
    # Each delete is held to one telemetry prefix and to the 180-day cutoff.
    assert [(p["from_"], p["to"], p["like"]) for p in cleanup.delete_params] == [("mcp", "mcq", "mcp.%"), ("agent", "agenu", "agent.%")]
    assert all(round(days_before(now, p["cutoff"])) == 180 for p in cleanup.delete_params)
    left = (await session.execute(text("SELECT event_type FROM event_log WHERE company_id = :c ORDER BY event_type"), {"c": tenant.company_id})).scalars().all()
    assert sorted(left) == ["invoice.created", "mcp.tool_called", "mcp_other"]

  @pytest.mark.asyncio
  async def test_never_calls_the_business_event_or_outbox_prunes(self, cleanup: Cleanup) -> None:
    cleanup.rollup_results = [1, 0]
    await cleanup.run()
    assert [name for name, _ in cleanup.rpc_calls] == [REMOVE, ROLLUP, ROLLUP]
    assert "prune" not in str(events_service._DELETE_TELEMETRY)

  @pytest.mark.asyncio
  async def test_catches_up_at_most_seven_telemetry_days_a_night(self, cleanup: Cleanup) -> None:
    cleanup.rollup_results = [1] * 10
    result = await cleanup.run()
    assert (result.rolled_up_days, result.failure) == (7, None)
    assert len(cleanup.calls_to(ROLLUP)) == 7

  @pytest.mark.asyncio
  async def test_skips_the_telemetry_purge_when_the_rollup_fails_and_answers_with_an_error(self, cleanup: Cleanup) -> None:
    cleanup.rollup_results = [RuntimeError("canceling statement due to statement timeout")]
    result = await cleanup.run()
    assert result.failure is not None
    # No telemetry row was deleted uncounted.
    assert cleanup.timeline == [REMOVE, ROLLUP]

  @pytest.mark.asyncio
  async def test_still_purges_the_other_prefix_when_one_delete_fails_and_answers_with_an_error(
    self, session: AsyncSession, tenant: Tenant, cleanup: Cleanup
  ) -> None:
    now = datetime.now(UTC)
    await insert_event(session, tenant, "agent.feedback", 200, now)
    await insert_event(session, tenant, "agent.feedback", 300, now)
    cleanup.delete_errors = [RuntimeError("boom"), None]
    result = await cleanup.run(now)
    assert str(result.failure) == "boom"
    assert result.deleted_telemetry == 2
    assert cleanup.timeline == [REMOVE, ROLLUP, "delete", "delete"]
    # The failed delete committed nothing; the calls around it did.
    assert cleanup.committed == [REMOVE, ROLLUP, "delete"]

  @pytest.mark.asyncio
  async def test_starts_no_rollup_after_250_s_names_it_for_the_next_run_and_purges_nothing_uncounted(self, cleanup: Cleanup) -> None:
    # Every rollup counts a day and takes 60 s: the sixth would start at 300 s.
    def slow() -> None:
      cleanup.clock.now += 60

    cleanup.on_rpc[ROLLUP] = slow
    cleanup.rollup_results = [1] * 10
    result = await cleanup.run()
    assert (result.failure, result.removed_personal_details, result.deleted_telemetry, result.rolled_up_days, result.deferred) == (None, 0, 0, 5, ["rollup"])
    assert cleanup.timeline == [REMOVE, *[ROLLUP] * 5]

  @pytest.mark.asyncio
  async def test_starts_no_delete_after_250_s_and_names_the_purge_for_the_next_run(self, session: AsyncSession, tenant: Tenant, cleanup: Cleanup) -> None:
    now = datetime.now(UTC)
    for days in range(181, 187):
      await insert_event(session, tenant, "mcp.tool_called", days, now)

    def slow() -> None:
      cleanup.clock.now += 260

    # The first delete takes 260 s: the second would start past the budget.
    cleanup.on_delete = slow
    result = await cleanup.run(now)
    assert (result.failure, result.removed_personal_details, result.deleted_telemetry, result.rolled_up_days, result.deferred) == (
      None,
      0,
      6,
      0,
      ["telemetry_purge"],
    )
    assert cleanup.timeline == [REMOVE, ROLLUP, "delete"]

  @pytest.mark.asyncio
  async def test_takes_the_personal_details_out_a_batch_per_call_until_none_is_left(self, cleanup: Cleanup) -> None:
    cleanup.remove_results = [4000, 1200, 0]
    result = await cleanup.run()
    assert (result.removed_personal_details, result.deleted_telemetry, result.rolled_up_days, result.deferred, result.failure) == (5200, 0, 0, [], None)
    assert cleanup.timeline == [REMOVE, REMOVE, REMOVE, ROLLUP, "delete", "delete"]
    # Every call is committed on its own, as every PostgREST request was.
    assert cleanup.committed == cleanup.timeline
    # The database defines the 30 days; the cron only sizes the batch.
    assert cleanup.calls_to(REMOVE) == [{"p_limit": 2000}] * 3

  @pytest.mark.asyncio
  async def test_stops_after_forty_batches_names_the_step_and_still_runs_the_telemetry_steps(self, cleanup: Cleanup) -> None:
    cleanup.remove_results = [4000] * 50
    result = await cleanup.run()
    assert (result.failure, result.removed_personal_details, result.deleted_telemetry, result.rolled_up_days, result.deferred) == (
      None,
      160_000,
      0,
      0,
      ["personal_details"],
    )
    assert len(cleanup.calls_to(REMOVE)) == 40
    assert cleanup.timeline[40:] == [ROLLUP, "delete", "delete"]

  @pytest.mark.asyncio
  async def test_ends_the_step_at_a_failed_batch_still_runs_the_telemetry_steps_and_answers_with_an_error(self, cleanup: Cleanup) -> None:
    cleanup.remove_results = [RuntimeError("canceling statement due to statement timeout")]
    result = await cleanup.run()
    assert result.failure is not None
    assert cleanup.timeline == [REMOVE, ROLLUP, "delete", "delete"]


class TestEventsCleanupActor:
  """The actor's answer: the TS route's JSON on success (with `deferred` only when a step waits), and a raise (the
  route's 5xx) after committing what the run did."""

  @pytest.fixture
  def actor_world(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from api.events import jobs

    state: dict[str, Any] = {"commits": 0}

    class FakeSession:
      async def __aenter__(self) -> "FakeSession":
        return self

      async def __aexit__(self, *exc: Any) -> None:
        return None

      async def commit(self) -> None:
        state["commits"] += 1

    async def fake_cleanup(session: Any, log: Any, *, commit: Any, **kwargs: Any) -> events_service.CleanupResult:
      state["commit"] = commit
      return state["result"]

    monkeypatch.setattr(jobs, "AsyncSessionMaker", FakeSession)
    monkeypatch.setattr(jobs.service, "cleanup_event_log", fake_cleanup)
    state["jobs"] = jobs
    return state

  @pytest.mark.asyncio
  async def test_answers_the_summary_with_deferred_only_when_a_step_waits(self, actor_world: dict[str, Any]) -> None:
    cutoff = datetime.now(UTC)
    actor_world["result"] = events_service.CleanupResult(telemetry_cutoff=cutoff, removed_personal_details=2, deleted_telemetry=3, rolled_up_days=1)
    assert await actor_world["jobs"]._events_cleanup() == {"success": True, "removedPersonalDetails": 2, "deletedTelemetry": 3, "rolledUpDays": 1}
    actor_world["result"] = events_service.CleanupResult(telemetry_cutoff=cutoff, deferred=["rollup"])
    assert (await actor_world["jobs"]._events_cleanup())["deferred"] == ["rollup"]

  @pytest.mark.asyncio
  async def test_raises_when_a_step_failed_and_hands_the_cleanup_its_sessions_commit(self, actor_world: dict[str, Any]) -> None:
    actor_world["result"] = events_service.CleanupResult(telemetry_cutoff=datetime.now(UTC), failure=RuntimeError("rollup down"))
    with pytest.raises(actor_world["jobs"].EventsCleanupFailed, match="rollup down"):
      await actor_world["jobs"]._events_cleanup()
    # The cleanup commits each call through the actor's session; the actor commits nothing after it.
    assert actor_world["commits"] == 0
    await actor_world["commit"]()
    assert actor_world["commits"] == 1

  def test_runs_within_the_routes_max_duration_and_is_never_retried(self) -> None:
    # The TS route's maxDuration = 300. A failed run waits for the next night's run (one 500 in the TS) instead of
    # rerunning the whole cleanup on the worker's retry policy; a run the limit cuts short keeps every call it committed
    # (TestCleanupCommitsEachCall).
    from api.events import jobs as _jobs  # noqa: F401 (declares the actor)
    from api.worker import broker

    options = broker.get_actor("events.cleanup").options
    assert options["time_limit"] == 300_000
    assert options["max_retries"] == 0


@pytest.fixture(scope="module")
def cleanup_scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "events_cleanup_commits") as url:
    yield url


class TestCleanupCommitsEachCall:
  """A run cut short keeps the calls it finished, as each PostgREST request was committed on its own. Needs a database
  whose transactions really commit (api.tests.fixtures.scratch)."""

  @pytest.mark.asyncio
  async def test_a_kill_after_two_batches_keeps_both_and_each_batch_runs_under_the_8_s_timeout(
    self, cleanup_scratch_url: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    engine = create_async_engine(dsn=cleanup_scratch_url, application_name="test_events_cleanup_commits", pool_size=2, pool_recycle=-1)
    try:
      async with AsyncSession(engine, expire_on_commit=False) as seed:
        ids = []
        for n in range(3):
          outbox_id = await events_repository.enqueue_event(
            seed, event_type="invoice.created", company_id=None, payload={"n": n}, consumer_ids=["webhooks"]
          )
          assert outbox_id is not None
          ids.append(outbox_id)
        await seed.execute(text("UPDATE event_deliveries SET status = 'done', done_at = now() WHERE outbox_id = ANY(:ids)"), {"ids": ids})
        await seed.execute(text("UPDATE event_outbox SET created_at = now() - interval '40 days' WHERE id = ANY(:ids)"), {"ids": ids})
        await seed.commit()

      real_remove = retention.remove_event_personal_details
      timeouts: list[str] = []

      async def remove_then_killed(session: AsyncSession, *, p_limit: int) -> int:
        timeouts.append((await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one())
        if len(timeouts) == 3:
          # The worker's time limit (or a kill) lands while the third batch runs: nothing catches it.
          raise asyncio.CancelledError
        return await real_remove(session, p_limit=p_limit)

      monkeypatch.setattr(events_service, "PERSONAL_DETAILS_BATCH", 1)
      monkeypatch.setattr(retention, "remove_event_personal_details", remove_then_killed)
      async with AsyncSession(engine, expire_on_commit=False) as run:
        with pytest.raises(asyncio.CancelledError):
          await events_service.cleanup_event_log(run, structlog.get_logger("test"), commit=run.commit)

      assert timeouts == ["8s", "8s", "8s"]
      async with AsyncSession(engine) as check:
        removed = (
          await check.execute(text("SELECT count(*) FROM event_outbox WHERE id = ANY(:ids) AND personal_details_removed_at IS NOT NULL"), {"ids": ids})
        ).scalar_one()
      assert removed == 2
    finally:
      await engine.dispose()
