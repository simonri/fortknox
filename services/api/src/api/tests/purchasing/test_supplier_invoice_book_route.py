"""Port of src/app/api/supplier-invoices/[id]/book/__tests__/route.test.ts (15): POST /supplier-invoices/{id}/book,
the deferred "Bokför" step (#967).

The invoice, settings and fiscal periods are rows. The TS mocked createSupplierInvoiceRegistrationEntry,
createSchedulesForSupplierInvoice, cancelOrphanedPaymentEntry and anchorSupplierInvoiceDocument; `book` stands in for
them and records the calls. "Another request booked first" is a concurrent booking that lands while the entry is
generated.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import accruals_from_invoices, cancel_orphaned_entry, supplier_invoice_underlag
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.accruals_from_invoices import ScheduleCreationResult
from api.bookkeeping.service import AccruedCostPeriodLockedError
from api.models.user import User
from api.supplier_invoices import book_service
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import replica
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.si_fakes import insert_si, put
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Book:
  session: AsyncSession
  company: UUID
  user: User
  entry_answer: Any = "real"
  concurrent_booking: str | None = None
  entry_calls: list[tuple[Any, ...]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)
  schedule_calls: list[tuple[Any, ...]] = field(default_factory=list)
  schedule_failed: int = 0
  releases_failed: int = 0
  cancel_calls: list[tuple[Any, ...]] = field(default_factory=list)
  anchor_calls: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Book:
  b = Book(session, company, user)

  async def registration(*args: Any) -> Any:
    b.entry_calls.append(args)
    if b.concurrent_booking is not None:
      other = await posted_entry(session, company, user)
      await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :e WHERE id = :id"), {"e": other, "id": b.concurrent_booking})
    if b.entry_answer is None:
      return None
    if isinstance(b.entry_answer, Exception):
      raise b.entry_answer
    entry_id = str(await posted_entry(session, company, user))
    b.entry_ids.append(entry_id)
    return {"id": entry_id}

  async def schedules(*args: Any) -> ScheduleCreationResult:
    b.schedule_calls.append(args)
    return ScheduleCreationResult(created=0, failed=b.schedule_failed, releases_failed=b.releases_failed)

  async def cancel(*args: Any) -> None:
    b.cancel_calls.append(args)

  async def anchor(*args: Any) -> None:
    b.anchor_calls.append(args)

  monkeypatch.setattr(entries, "create_supplier_invoice_registration_entry", registration)
  monkeypatch.setattr(accruals_from_invoices, "create_schedules_for_supplier_invoice", schedules)
  monkeypatch.setattr(cancel_orphaned_entry, "cancel_orphaned_payment_entry", cancel)
  monkeypatch.setattr(supplier_invoice_underlag, "anchor_supplier_invoice_document", anchor)
  return b


async def unbooked(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  """makeUnbookedInvoice: a registered invoice with no registration verifikat, from a 'company' supplier."""
  return await insert_si(session, company, user.id, **columns)


async def accrual_settings(session: AsyncSession, company: UUID) -> None:
  await set_settings(session, company, accounting_method="accrual")


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/book"


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", url(str(uuid4())))).status_code == 401


async def test_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(url(str(uuid4())))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"


async def test_rejects_an_already_booked_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book) -> None:
  invoice = await unbooked(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BOOK_ALREADY_BOOKED"
  assert book.entry_calls == []


async def test_rejects_paid_invoices(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book) -> None:
  invoice = await unbooked(session, company, user, status="paid", remaining_amount=0, paid_amount=12500)
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BOOK_INVALID_STATUS"


async def standing_registration(session: AsyncSession, company: UUID, user: User, invoice: str, status: str = "posted") -> str:
  """A registration verifikat booked from the invoice that the invoice no longer names."""
  entry = await posted_entry(session, company, user)
  async with replica(session):
    await session.execute(
      text("UPDATE journal_entries SET source_type = 'supplier_invoice_registered', source_id = CAST(:si AS uuid), status = :s WHERE id = :id"),
      {"si": invoice, "s": status, "id": entry},
    )
  return str(entry)


async def test_hands_the_invoice_back_to_a_registration_that_still_stands_instead_of_booking_it_again(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await unbooked(session, company, user)
  standing = await standing_registration(session, company, user, invoice)
  await accrual_settings(session, company)
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BOOK_ALREADY_BOOKED"
  row = await fetch_row(session, "supplier_invoices", invoice)
  assert row is not None
  assert str(row["registration_journal_entry_id"]) == standing
  assert book.entry_calls == []


async def test_a_reversed_registration_without_a_correction_does_not_stand(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  """standing-registration.ts, beyond the route file's cases: a stornoed registration leaves the invoice to be booked."""
  invoice = await unbooked(session, company, user)
  await standing_registration(session, company, user, invoice, status="reversed")
  await accrual_settings(session, company)
  assert (await client.post(url(invoice))).status_code == 200
  assert len(book.entry_calls) == 1


async def test_fails_closed_when_the_standing_registration_cannot_be_looked_up(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book, monkeypatch: pytest.MonkeyPatch
) -> None:
  async def boom(*_args: Any) -> Any:
    raise RuntimeError("boom")

  monkeypatch.setattr(book_service, "find_standing_registration", boom)
  invoice = await unbooked(session, company, user)
  await accrual_settings(session, company)
  res = await client.post(url(invoice))
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_BOOK_FAILED"
  assert book.entry_calls == []


async def test_fails_closed_when_company_settings_cannot_be_read(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  # No company_settings row: the `.single()` read errors (PGRST116), which the service refuses as SI_BOOK_FAILED.
  invoice = await unbooked(session, company, user)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  res = await client.post(url(invoice))
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_BOOK_FAILED"
  assert book.entry_calls == []


async def test_rejects_booking_under_the_cash_method(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book) -> None:
  invoice = await unbooked(session, company, user)
  await set_settings(session, company, accounting_method="cash")
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BOOK_CASH_METHOD"
  assert book.entry_calls == []


async def test_refuses_a_locked_period_with_period_locked_before_generating_the_entry(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await unbooked(session, company, user)
  await accrual_settings(session, company)
  period = await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
  await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-02-01T00:00:00Z' WHERE id = :id"), {"id": period})
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "PERIOD_LOCKED"
  assert book.entry_calls == []


async def test_returns_400_when_no_fiscal_period_covers_the_invoice_date(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await unbooked(session, company, user)
  await accrual_settings(session, company)
  book.entry_answer = None
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BOOK_NO_FISCAL_PERIOD"


async def test_cancels_the_entry_and_returns_409_when_another_request_booked_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await unbooked(session, company, user)
  await accrual_settings(session, company)
  book.concurrent_booking = invoice
  res = await client.post(url(invoice))
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_BOOK_CONFLICT"
  assert len(book.cancel_calls) == 1
  _, company_arg, user_arg, entry_arg, explanation = book.cancel_calls[0]
  assert (company_arg, str(user_arg), entry_arg) == (str(company), str(user.id), book.entry_ids[0])
  assert isinstance(explanation, str)
  assert book.anchor_calls == []


async def test_books_the_registration_entry_and_links_it(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book) -> None:
  invoice = await unbooked(session, company, user)
  await accrual_settings(session, company)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  body = res.json()
  assert body["journal_entry_id"] == book.entry_ids[0]
  assert body["data"]["registration_journal_entry_id"] == book.entry_ids[0]
  assert len(book.entry_calls) == 1
  assert book.schedule_calls == []
  assert len(book.anchor_calls) == 1
  assert book.anchor_calls[0][1:] == (str(company), invoice)


async def test_creates_accrual_schedules_and_surfaces_failures_as_warnings(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await unbooked(session, company, user)
  await put(
    session,
    "supplier_invoice_items",
    {
      "supplier_invoice_id": invoice,
      "description": "Hyra Q3",
      "account_number": "5010",
      "line_total": 3000,
      "accrual_period_start": "2026-07-01",
      "accrual_period_end": "2026-09-30",
      "accrual_balance_account": "1710",
    },
  )
  await accrual_settings(session, company)
  book.schedule_failed = 1
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert len(book.schedule_calls) == 1
  assert res.json()["warnings"][0]["code"] == "ACCRUAL_SCHEDULE_FAILED"


async def accrued_invoice(session: AsyncSession, company: UUID, user: User) -> str:
  """An upplupen kostnad (29xx): its months post right after the registration."""
  invoice = await unbooked(session, company, user, invoice_date="2026-10-05")
  await put(
    session,
    "supplier_invoice_items",
    {
      "supplier_invoice_id": invoice,
      "description": "El juli-september",
      "account_number": "5020",
      "line_total": 3000,
      "accrual_period_start": "2026-07-01",
      "accrual_period_end": "2026-09-30",
      "accrual_balance_account": "2990",
    },
  )
  await accrual_settings(session, company)
  return invoice


async def test_warns_when_an_upplupen_kostnad_month_could_not_post_after_the_booking(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await accrued_invoice(session, company, user)
  book.releases_failed = 1
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert [w["code"] for w in res.json()["warnings"]] == ["ACCRUAL_RELEASE_FAILED"]


async def test_answers_a_locked_upplupen_kostnad_month_with_its_code_and_books_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, book: Book
) -> None:
  invoice = await accrued_invoice(session, company, user)
  # The registration builder refuses before it posts (every door).
  book.entry_answer = AccruedCostPeriodLockedError([{"date": "2026-08-31", "reason": "period_locked_at_set"}])
  res = await client.post(url(invoice))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_ACCRUED_COST_PERIOD_LOCKED"
  assert error["details"]["blocked"][0]["date"] == "2026-08-31"
  assert book.schedule_calls == []
