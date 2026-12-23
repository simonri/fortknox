"""Port of src/lib/invoices/__tests__/book-invoice-deferred.test.ts (7 cases): book_invoice_deferred against a real
invoice row.

The TS mocked createInvoiceJournalEntry, createSchedulesForCustomerInvoice, cancelOrphanedPaymentEntry and
linkToJournalEntry, and answered the CAS claim and the delivery-document lookup from a queue. Here the same four
collaborators are recorded fakes, the CAS claim is the real UPDATE against the invoice row (a lost claim is a row
another request already booked), and the delivery-document lookup answers what the queued RPC returned.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.delivered_invoice_document import DeliveredInvoiceDocument
from api.bookkeeping.service import FiscalPeriodNotFoundError
from api.invoices import book_service
from api.invoices.book_service import INVOICE_BOOKABLE_STATUSES, book_invoice_deferred
from api.invoices.rows import select_invoice_with_customer_and_items
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_draft_entry, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOG = structlog.get_logger("test")


@dataclass
class Fakes:
  entry: Any = None
  entry_error: BaseException | None = None
  document_id: Any = "document-1"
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

  async def latest(session: AsyncSession, *args: Any) -> Any:
    return DeliveredInvoiceDocument(f.document_id)

  async def link(session: AsyncSession, *args: Any) -> Any:
    f.link_calls.append(args)
    return {"id": "document-1"}

  async def schedules(session: AsyncSession, *args: Any) -> Any:
    f.schedule_calls.append(args)
    return f.schedules

  monkeypatch.setattr(book_service, "create_invoice_journal_entry", create)
  monkeypatch.setattr(book_service, "cancel_orphaned_payment_entry", cancel)
  monkeypatch.setattr(book_service, "delivered_invoice_document", latest)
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


async def book(session: AsyncSession, company: UUID, user: User, invoice: dict[str, Any]) -> Any:
  return await book_invoice_deferred(session, company_id=company, user_id=user.id, invoice=invoice, entity_type="aktiebolag", log=LOG)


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
  assert options["posting"]()["linkBasis"]["link_basis"] == "user_created"
  assert (company_arg, user_arg, invoice_arg["id"], entity_type, customer_name) == (company, user.id, invoice["id"], "aktiebolag", "Kunden AB")
  assert fakes.link_calls == [(company, "document-1", str(entry_id), {"link_basis": "system_derived", "link_evidence": None})]
  assert len(fakes.schedule_calls) == 1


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
  fakes.document_id = None
  fakes.schedules = type("Accrual", (), {"created": 0, "failed": 1, "releases_failed": 0})()

  result = await book(session, company, user, invoice)

  assert result.ok is True
  assert [w["code"] for w in result.warnings] == ["ACCRUAL_SCHEDULE_FAILED"]
