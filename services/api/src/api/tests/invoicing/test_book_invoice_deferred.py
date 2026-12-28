"""Port of src/lib/invoices/__tests__/book-invoice-deferred.test.ts (12 cases): book_invoice_deferred against a
real invoice row.

The TS mocked createInvoiceJournalEntry, createSchedulesForCustomerInvoice, cancelOrphanedPaymentEntry and
linkToJournalEntry, and answered the CAS claim and the delivery-document lookup from a queue. Here the same four
collaborators are recorded fakes, the CAS claim is the real UPDATE against the invoice row (a lost claim is a row
another request already booked), and the two delivery-history readers answer what the queued RPCs returned, through the real
delivered_invoice_document.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.accruals_from_invoices import ACCRUAL_RELEASE_FAILED_WARNING
from api.bookkeeping.service import FiscalPeriodNotFoundError
from api.invoices import book_service, delivery_summaries
from api.invoices.book_service import INVOICE_BOOKABLE_STATUSES, book_invoice_deferred
from api.invoices.rows import select_invoice_with_customer_and_items
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.invoicing.conftest import insert_customer, insert_draft_entry, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOG = structlog.get_logger("test")
# What the session's reader answers when there is no auth.uid(), as on the service role.
SESSION_REFUSAL = RpcError("not authorized to list invoice delivery summaries", "42501")


def delivery(document_id: str | None, sent_at: str | None, status: str = "sent") -> dict[str, Any]:
  """A delivery as the summary readers list it; a completed email delivery archived the PDF it sent."""
  return {"id": f"delivery-{document_id}", "status": status, "document_attachment_id": document_id, "sent_at": sent_at}


class RecordingLog:
  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []

  def error(self, event: str, **fields: Any) -> None:
    self.errors.append((event, fields))


@dataclass
class Fakes:
  entry: Any = None
  entry_error: BaseException | None = None
  # What each reader answers: rows, or the refusal it raises.
  session_history: list[dict[str, Any]] | RpcError = field(default_factory=lambda: [delivery("document-1", "2026-11-25T16:33:41+00:00")])
  service_history: list[dict[str, Any]] | RpcError = field(default_factory=list)
  session_reads: list[tuple[Any, ...]] = field(default_factory=list)
  service_reads: list[tuple[Any, ...]] = field(default_factory=list)
  schedules: Any = field(default_factory=lambda: type("Accrual", (), {"created": 0, "failed": 0, "releases_failed": 0})())
  create_calls: list[tuple[Any, ...]] = field(default_factory=list)
  cancel_calls: list[tuple[Any, ...]] = field(default_factory=list)
  link_calls: list[tuple[Any, ...]] = field(default_factory=list)
  schedule_calls: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  f = Fakes()

  async def create(session: AsyncSession, *args: Any) -> Any:
    f.create_calls.append(args)
    if f.entry_error is not None:
      raise f.entry_error
    return f.entry

  async def cancel(session: AsyncSession, *args: Any) -> None:
    f.cancel_calls.append(args)

  def answer(history: list[dict[str, Any]] | RpcError) -> list[dict[str, Any]]:
    if isinstance(history, RpcError):
      raise history
    return history

  async def session_reader(session: AsyncSession, *args: Any) -> Any:
    f.session_reads.append(args)
    return answer(f.session_history)

  async def service_reader(session: AsyncSession, *args: Any) -> Any:
    f.service_reads.append(args)
    return answer(f.service_history)

  async def link(session: AsyncSession, *args: Any) -> Any:
    f.link_calls.append(args)
    return {"id": "document-1"}

  async def schedules(session: AsyncSession, *args: Any) -> Any:
    f.schedule_calls.append(args)
    return f.schedules

  monkeypatch.setattr(book_service, "create_invoice_journal_entry", create)
  monkeypatch.setattr(book_service, "cancel_orphaned_payment_entry", cancel)
  monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries", session_reader)
  monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries_for_service", service_reader)
  monkeypatch.setattr(book_service, "link_to_journal_entry", link)
  monkeypatch.setattr(book_service, "create_schedules_for_customer_invoice", schedules)
  return f


async def sent_invoice(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  """makeSentInvoice: a sent, unbooked invoice for Kunden AB dated 2024-06-15."""
  customer = await insert_customer(session, company, user.id, "Kunden AB")
  invoice_id = await insert_invoice(session, company, user.id, status="sent", invoice_number="2024-001", customer_id=customer, invoice_date=date(2024, 6, 15))
  invoice = await select_invoice_with_customer_and_items(session, str(invoice_id), company)
  assert invoice is not None
  return invoice


async def book(session: AsyncSession, company: UUID, user: User, invoice: dict[str, Any], log: Any = LOG) -> Any:
  return await book_invoice_deferred(session, company_id=company, user_id=user.id, invoice=invoice, entity_type="aktiebolag", log=log)


async def test_exports_the_bookable_statuses_the_routes_guard_on() -> None:
  assert list(INVOICE_BOOKABLE_STATUSES) == ["sent", "overdue"]


async def test_books_the_revenue_entry_claims_the_invoice_and_links_the_delivered_pdf(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  invoice = await sent_invoice(session, company, user)
  entry_id = await insert_draft_entry(session, company, user.id, source_id=UUID(invoice["id"]))
  fakes.entry = {"id": str(entry_id)}

  result = await book(session, company, user, invoice)

  assert result.ok is True
  assert result.invoice is not None and result.invoice["journal_entry_id"] == str(entry_id)
  assert result.journal_entry_id == str(entry_id)
  assert result.warnings == []
  assert len(fakes.create_calls) == 1
  company_arg, user_arg, invoice_arg, entity_type, customer_name, options = fakes.create_calls[0]
  assert options["posting"]()["link_basis"]["link_basis"] == "user_created"
  assert (company_arg, user_arg, invoice_arg["id"], entity_type, customer_name) == (company, user.id, invoice["id"], "aktiebolag", "Kunden AB")
  assert fakes.link_calls == [(company, "document-1", str(entry_id), {"link_basis": "system_derived", "link_evidence": None})]
  assert fakes.session_reads == [(company, invoice["id"])]
  assert fakes.service_reads == []
  assert len(fakes.schedule_calls) == 1


async def booked_with_history(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> tuple[Any, dict[str, Any], str, RecordingLog]:
  invoice = await sent_invoice(session, company, user)
  entry_id = await insert_draft_entry(session, company, user.id, source_id=UUID(invoice["id"]))
  fakes.entry = {"id": str(entry_id)}
  log = RecordingLog()
  result = await book(session, company, user, invoice, log)
  assert result.ok is True
  assert result.journal_entry_id == str(entry_id)
  return result, invoice, str(entry_id), log


async def test_links_the_delivered_pdf_when_the_booking_runs_on_the_service_role(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  # The MCP, v1 and grant doors book on the service role, where auth.uid() is null: the session's reader refuses.
  fakes.session_history = SESSION_REFUSAL
  # Newest first, as the reader lists them: a later manual mark keeps no file, so the emailed copy is the one linked.
  fakes.service_history = [
    delivery(None, "2026-11-26T09:00:00+00:00", "marked_sent"),
    delivery("document-2", "2026-11-25T16:33:41+00:00"),
    delivery(None, None, "failed"),
    delivery("document-1", "2026-11-20T08:00:00+00:00"),
  ]

  result, invoice, entry_id, _log = await booked_with_history(session, company, user, fakes)

  assert result.warnings == []
  assert fakes.service_reads == [(company, user.id, invoice["id"])]
  assert fakes.link_calls == [(company, "document-2", entry_id, {"link_basis": "system_derived", "link_evidence": None})]


async def test_books_and_warns_when_neither_reader_can_read_the_delivery_history(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  fakes.session_history = SESSION_REFUSAL
  # A session has no EXECUTE on the service sibling.
  fakes.service_history = RpcError("permission denied for function list_invoice_delivery_summaries_for_service", "42501")

  result, invoice, _entry_id, log = await booked_with_history(session, company, user, fakes)

  assert [w["code"] for w in result.warnings] == ["PDF_LINK_FAILED"]
  assert fakes.link_calls == []
  assert log.errors == [
    (
      "failed to find delivered invoice PDF for deferred booking",
      {"error": repr(fakes.service_history), "invoiceId": invoice["id"], "sessionReadCode": "42501", "sessionReadError": SESSION_REFUSAL.message},
    )
  ]


async def test_does_not_ask_the_service_reader_when_the_session_read_fails_for_another_reason(
  session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  fakes.session_history = RpcError("canceling statement due to statement timeout", "57014")

  result, invoice, _entry_id, log = await booked_with_history(session, company, user, fakes)

  assert [w["code"] for w in result.warnings] == ["PDF_LINK_FAILED"]
  assert fakes.service_reads == []
  assert fakes.link_calls == []
  assert log.errors == [("failed to find delivered invoice PDF for deferred booking", {"error": repr(fakes.session_history), "invoiceId": invoice["id"]})]


async def test_links_nothing_and_warns_nothing_when_no_delivery_kept_a_file(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  fakes.session_history = SESSION_REFUSAL
  fakes.service_history = [delivery(None, "2026-11-25T16:33:40+00:00", "marked_sent")]

  result, _invoice, _entry_id, _log = await booked_with_history(session, company, user, fakes)

  assert result.warnings == []
  assert fakes.link_calls == []


async def test_returns_invoice_book_no_fiscal_period_when_no_period_covers_the_date(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  fakes.entry = None

  result = await book(session, company, user, await sent_invoice(session, company, user))

  assert (result.ok, result.kind, result.error_code, result.details) == (False, "code", "INVOICE_BOOK_NO_FISCAL_PERIOD", {"invoiceDate": "2024-06-15"})


async def test_cancels_the_orphaned_entry_and_reports_a_conflict_when_the_cas_claim_loses(
  session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  invoice = await sent_invoice(session, company, user)
  entry_id = await insert_draft_entry(session, company, user.id, source_id=UUID(invoice["id"]))
  # Another request booked the invoice first: the CAS on journal_entry_id IS NULL matches no row.
  winner = await insert_draft_entry(session, company, user.id, source_id=UUID(invoice["id"]))
  await session.execute(text("UPDATE invoices SET journal_entry_id = :j WHERE id = :i"), {"j": winner, "i": invoice["id"]})
  fakes.entry = {"id": str(entry_id)}

  result = await book(session, company, user, invoice)

  assert (result.ok, result.kind, result.error_code) == (False, "code", "INVOICE_BOOK_CONFLICT")
  assert len(fakes.cancel_calls) == 1
  cancel_company, cancel_user, cancel_entry, reason = fakes.cancel_calls[0]
  assert (cancel_company, cancel_user, cancel_entry) == (company, user.id, str(entry_id))
  assert isinstance(reason, str)


async def test_passes_typed_bookkeeping_errors_through_as_domain_failures(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  domain_error = FiscalPeriodNotFoundError()
  fakes.entry_error = domain_error

  result = await book(session, company, user, await sent_invoice(session, company, user))

  assert (result.ok, result.kind, result.error) == (False, "domain", domain_error)
  assert fakes.cancel_calls == []


async def test_maps_unknown_engine_failures_to_invoice_book_failed(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  fakes.entry_error = RuntimeError("network down")

  result = await book(session, company, user, await sent_invoice(session, company, user))

  assert (result.ok, result.kind, result.error_code) == (False, "code", "INVOICE_BOOK_FAILED")


async def test_reports_accrual_schedule_failures_as_warnings_not_errors(session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  invoice = await sent_invoice(session, company, user)
  entry_id = await insert_draft_entry(session, company, user.id, source_id=UUID(invoice["id"]))
  fakes.entry = {"id": str(entry_id)}
  # No delivered PDF found.
  fakes.session_history = []
  fakes.schedules = type("Accrual", (), {"created": 0, "failed": 1, "releases_failed": 0})()

  result = await book(session, company, user, invoice)

  assert result.ok is True
  assert [w["code"] for w in result.warnings] == ["ACCRUAL_SCHEDULE_FAILED"]


async def test_warns_when_an_upplupen_intakt_month_could_not_post_right_after_the_booking(
  session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  fakes.session_history = []
  fakes.schedules = type("Accrual", (), {"created": 1, "failed": 0, "releases_failed": 1})()

  result, _invoice, _entry_id, _log = await booked_with_history(session, company, user, fakes)

  assert [w["code"] for w in result.warnings] == ["ACCRUAL_RELEASE_FAILED"]
  assert result.warnings[0]["message"] == ACCRUAL_RELEASE_FAILED_WARNING["message_sv"]
  assert "Bokför förfallna" in result.warnings[0]["message"]
