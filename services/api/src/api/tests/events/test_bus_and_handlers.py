"""Ports of src/lib/events/__tests__/bus.test.ts, src/lib/events/handlers/__tests__/event-log-handler.test.ts,
document-read-handler.test.ts and src/app/api/events/cleanup/cron/__tests__/route.test.ts.

The TS mocked the service client; here event_log rows are written to the real table in the test's transaction, and a
failing insert is simulated by replacing `insert_event_log_rows`.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import service as documents_service
from api.events import bus as bus_module
from api.events import service as events_service
from api.events.bus import EventBus
from api.events.handlers import event_log
from api.events.handlers.document_read import register_document_read_handler
from api.events.types import (
  CustomerCreated,
  DocumentUploaded,
  InvoiceCreated,
  JournalEntryCommitted,
  JournalEntryDrafted,
  McpToolCalled,
  PeriodLocked,
  ReceiptExtracted,
  SupplierInvoiceExtracted,
  SupplierInvoiceReceived,
  TransactionSynced,
  event,
)
from api.tests.events.conftest import Tenant, capture_log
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
  @pytest.mark.parametrize(
    "noise",
    [
      lambda u, c: JournalEntryDrafted(entry={}, user_id=u, company_id=c),
      lambda u, c: ReceiptExtracted(receipt={}, document_id=None, confidence=0.9, user_id=u, company_id=c),
      lambda u, c: SupplierInvoiceReceived(inbox_item={}, user_id=u, company_id=c),
      lambda u, c: SupplierInvoiceExtracted(inbox_item={}, confidence=0.9, user_id=u, company_id=c),
    ],
    ids=["journal_entry.drafted", "receipt.extracted", "supplier_invoice.received", "supplier_invoice.extracted"],
  )
  async def test_does_not_persist_excluded_noise_events(self, session: AsyncSession, tenant: Tenant, log_bus: EventBus, noise: Any) -> None:
    await log_bus.emit(event(noise(str(tenant.user_id), str(tenant.company_id))), session=session)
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

  def test_extract_entity_id_prefers_entities_then_flat_ids_then_corrected_and_reversal(self) -> None:
    assert event_log.extract_entity_id({"entry": {"id": "a"}, "connectionId": "b"}) == "a"
    assert event_log.extract_entity_id({"entry": {"id": 7}, "invoice": {"id": "i"}}) == "i"
    assert event_log.extract_entity_id({"connectionId": "c", "invoiceId": "d"}) == "c"
    assert event_log.extract_entity_id({"articleId": "x"}) == "x"
    assert event_log.extract_entity_id({"original": {"id": "o"}, "corrected": {"id": "k"}}) == "k"
    assert event_log.extract_entity_id({"originalEntry": {"id": "o"}, "reversalEntry": {"id": "r"}}) == "r"
    assert event_log.extract_entity_id({"tool": "x"}) is None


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
  async def test_never_fails_the_upload_when_queueing_fails(self, read_bus: tuple[EventBus, FakeQueue]) -> None:
    bus, queue = read_bus
    queue.error = RuntimeError("database unavailable")
    assert await upload(bus, "co-1") is None


# ── event_log cleanup cron ───────────────────────────────────────────────────────────────────────────────────────


async def insert_event(session: AsyncSession, tenant: Tenant, event_type: str, days_ago: float, now: datetime) -> None:
  await session.execute(
    text("INSERT INTO event_log (user_id, company_id, event_type, data, created_at) VALUES (:u, :c, :t, '{}'::jsonb, :at)"),
    {"u": tenant.user_id, "c": tenant.company_id, "t": event_type, "at": now - timedelta(days=days_ago)},
  )


class TestEventLogCleanup:
  @pytest.mark.asyncio
  async def test_runs_two_passes_delivery_at_30_days_telemetry_excluded_everything_at_180(self, session: AsyncSession, tenant: Tenant) -> None:
    now = datetime.now(UTC)
    await insert_event(session, tenant, "invoice.created", 31, now)  # pass 1
    await insert_event(session, tenant, "invoice.created", 29, now)  # kept
    await insert_event(session, tenant, "mcp.tool_called", 31, now)  # kept: telemetry lives 180 days
    await insert_event(session, tenant, "agent.feedback", 100, now)  # kept
    await insert_event(session, tenant, "mcp.tool_called", 181, now)  # pass 2
    await insert_event(session, tenant, "agent.feedback", 200, now)  # pass 2

    result = await events_service.cleanup_event_log(session, now)

    assert (result.deleted, result.deleted_delivery, result.deleted_telemetry) == (3, 1, 2)
    assert result.delivery_cutoff == now - timedelta(days=30)
    assert result.telemetry_cutoff == now - timedelta(days=180)
    left = (await session.execute(text("SELECT event_type FROM event_log WHERE company_id = :c ORDER BY event_type"), {"c": tenant.company_id})).scalars().all()
    assert left == ["agent.feedback", "invoice.created", "mcp.tool_called"]

  @pytest.mark.asyncio
  async def test_short_circuits_when_the_delivery_pass_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
    statements: list[str] = []

    class Boom:
      async def execute(self, statement: Any, params: Any = None) -> Any:
        statements.append(str(statement))
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
      await events_service.cleanup_event_log(Boom())  # type: ignore[arg-type]
    # The 180-day pass never ran; the cron actor raises, so the worker records the failed run.
    assert len(statements) == 1
