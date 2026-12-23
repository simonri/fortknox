"""Ports of src/lib/invoices/__tests__/issue-and-book-invoice.test.ts (13) and issue-credit-note.test.ts (6): the
issue paths without an email (api.invoices.issue_and_book) and the credit-note issuance (api.invoices.issue_credit_note).

The TS mocked the numbering, the PDF renderer, the journal writers, the accrual service, the document upload and the
manual delivery; those stay fakes here, patched on the module that calls them. The invoice rows, the status CAS, the
draft restore, the verifikat link and the voucher lookups run against real rows of the company, so a queued
`{ data: [{ id }] }` is a row the statement finds and `findCalls('invoices', 'update')` reads the row's state.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.booking_mode import credit_note_needs_journal_entry
from api.bookkeeping.rows import pg_row
from api.events.bus import event_bus
from api.invoices import issue_and_book, issue_credit_note, render_invoice_pdf
from api.invoices.issue_and_book import archive_issued_invoice_pdf, issue_and_book_invoice, mark_invoice_sent_and_book
from api.invoices.issue_credit_note import CreditNoteIssueFailure
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTINGS: dict[str, Any] = {
  "entity_type": "enskild_firma",
  "company_name": "Test Firma",
  "vat_registered": True,
  "vat_number": "SE556012579001",
  "clearing_number": None,
  "account_number": None,
  "bankgiro": "123-4567",
  "plusgiro": None,
  "swish": None,
  "iban": None,
  "accounting_method": "accrual",
}


class Calls:
  def __init__(self) -> None:
    self.log: dict[str, list[Any]] = {}

  def add(self, name: str, *args: Any) -> None:
    self.log.setdefault(name, []).append(args)

  def of(self, name: str) -> list[Any]:
    return self.log.get(name, [])


async def posted(
  session: AsyncSession, company: UUID, user: User, *, source_type: str = "manual", source_id: str | None = None, voucher_number: int | None = None
) -> str:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = '2026-01-01'"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  entry, _ = await insert_entry(
    session, company, user.id, period, [("1510", 1250, 0), ("3001", 0, 1250)], entry_date=date(2026, 7, 14), status="draft", source_type=source_type
  )
  number = (
    voucher_number
    or (await session.execute(text("SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
  )
  await session.execute(
    text("UPDATE journal_entries SET source_id = CAST(:s AS uuid), voucher_number = :n, status = 'posted' WHERE id = :id"),
    {"s": source_id, "n": number, "id": entry},
  )
  return str(entry)


async def invoice_status(session: AsyncSession, invoice_id: Any) -> tuple[str, str | None]:
  row = (await session.execute(text("SELECT status, journal_entry_id::text AS je FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
  return row.status, row.je


# ============================================================
# issue-and-book-invoice.test.ts
# ============================================================


class IssueWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.calls = Calls()
    self.number_error: Exception | None = None
    self.journal: Any = None
    self.upload_error: Exception | None = None
    self.emitted: list[str] = []

    async def ensure_invoice_number(_session: AsyncSession, company_id: Any, invoice: dict[str, Any]) -> str:
      self.calls.add("ensure_invoice_number", company_id, invoice["id"])
      if self.number_error:
        raise self.number_error
      invoice["invoice_number"] = invoice.get("invoice_number") or "F-2026010"
      return invoice["invoice_number"]

    async def create_invoice_journal_entry(_session: AsyncSession, *args: Any) -> Any:
      self.calls.add("create_invoice_journal_entry", *args)
      if isinstance(self.journal, Exception):
        raise self.journal
      return self.journal

    async def create_schedules(*args: Any) -> Any:
      self.calls.add("create_schedules", *args)

      class Created:
        created = 0
        failed = 0
        releases_failed = 0

      return Created()

    class Rendered:
      buffer = b"fake-pdf"

    async def render(**kwargs: Any) -> Any:
      self.calls.add("render", kwargs)
      return Rendered()

    async def upload_document(*args: Any) -> dict[str, Any]:
      self.calls.add("upload_document", *args)
      if self.upload_error:
        raise self.upload_error
      return {"id": "doc-1"}

    async def record_manual_invoice_delivery(_session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
      self.calls.add("record_manual_invoice_delivery", kwargs)
      return {"id": "delivery-1"}

    for name, fake in {
      "ensure_invoice_number": ensure_invoice_number,
      "create_invoice_journal_entry": create_invoice_journal_entry,
      "create_schedules_for_customer_invoice": create_schedules,
      "render_invoice_pdf_buffer": render,
      "upload_document": upload_document,
      "record_manual_invoice_delivery": record_manual_invoice_delivery,
    }.items():
      monkeypatch.setattr(issue_and_book, name, fake)

    real_emit = event_bus.emit

    async def emit(evt: Any, **kwargs: Any) -> Any:
      self.emitted.append(evt.type if hasattr(evt, "type") else type(evt).__name__)
      return await real_emit(evt, **kwargs)

    monkeypatch.setattr(event_bus, "emit", emit)

  async def draft(self, **overrides: Any) -> dict[str, Any]:
    """makeDraft: the draft invoice row, with its customer and no items."""
    customer_id = overrides.pop("customer_id", ...)
    if customer_id is ...:
      customer_id = await insert_customer(self.session, self.company, self.user.id)
    invoice_number = overrides.pop("invoice_number", "F-2026010")
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, status="draft", invoice_number=invoice_number, customer_id=customer_id)
    customer = None
    if customer_id is not None:
      customer = pg_row((await self.session.execute(text("SELECT * FROM customers WHERE id = :id"), {"id": customer_id})).mappings().one())
    return {**pg_row(await invoice_row(self.session, invoice_id)), "customer": customer, "items": [], **overrides}

  async def issue(self, invoice: dict[str, Any], settings: dict[str, Any] = SETTINGS) -> issue_and_book.IssueResult:
    return await issue_and_book_invoice(self.session, company_id=self.company, user_id=self.user.id, invoice=invoice, settings=settings)


@pytest.fixture
def issue_world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> IssueWorld:
  return IssueWorld(session, company, user, monkeypatch)


class TestIssueAndBookInvoice:
  async def test_rejects_when_the_payment_account_is_missing_before_number_allocation(self, issue_world: IssueWorld) -> None:
    bare = {**SETTINGS, "invoice_payment_accounts": {}, "bankgiro": None}
    result = await issue_world.issue(await issue_world.draft(invoice_number=None), bare)
    assert (result.ok, result.error_code, result.details) == (False, "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", {"currency": "SEK"})
    assert issue_world.calls.of("ensure_invoice_number") == []
    assert issue_world.calls.of("create_invoice_journal_entry") == []

  async def test_rejects_a_vat_registered_company_without_vat_number_before_number_allocation(self, issue_world: IssueWorld) -> None:
    result = await issue_world.issue(await issue_world.draft(invoice_number=None), {**SETTINGS, "vat_registered": True, "vat_number": None})
    assert (result.ok, result.error_code) == (False, "INVOICE_SEND_VAT_NUMBER_MISSING")
    assert issue_world.calls.of("ensure_invoice_number") == []
    assert issue_world.calls.of("create_invoice_journal_entry") == []

  async def test_issues_for_an_unregistered_company_without_vat_number(self, issue_world: IssueWorld) -> None:
    result = await issue_world.issue(await issue_world.draft(), {**SETTINGS, "vat_registered": False, "vat_number": None, "defer_invoice_booking": True})
    assert (result.ok, result.journal_entry_id, result.partial_failures) == (True, None, [])

  async def test_refuses_a_draft_whose_customer_was_deleted_before_a_number_is_taken(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    draft = await issue_world.draft(invoice_number=None, customer_id=None)
    result = await issue_world.issue(draft)
    assert (result.ok, result.error_code) == (False, "INVOICE_CUSTOMER_MISSING")
    assert issue_world.calls.of("ensure_invoice_number") == []
    assert await invoice_status(session, draft["id"]) == ("draft", None)
    assert issue_world.calls.of("create_invoice_journal_entry") == []

  async def test_fails_with_number_assign_failed_when_numbering_fails(self, issue_world: IssueWorld) -> None:
    issue_world.number_error = RuntimeError("sequence exhausted")
    result = await issue_world.issue(await issue_world.draft())
    assert (result.ok, result.error_code) == (False, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED")
    assert issue_world.calls.of("create_invoice_journal_entry") == []

  async def test_returns_mark_sent_race_when_another_request_flipped_the_draft_first(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    draft = await issue_world.draft()
    await session.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :id"), {"id": draft["id"]})
    result = await issue_world.issue(draft)
    assert (result.ok, result.error_code) == (False, "INVOICE_MARK_SENT_RACE")
    assert issue_world.calls.of("create_invoice_journal_entry") == []
    assert issue_world.calls.of("upload_document") == []

  async def test_restores_the_draft_and_fails_closed_when_the_journal_entry_cannot_be_created(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    issue_world.journal = RuntimeError("Period locked")
    draft = await issue_world.draft()
    result = await issue_world.issue(draft)
    assert (result.ok, result.error_code) == (False, "INVOICE_MARK_SENT_BOOK_FAILED")
    # The CAS flipped it to sent and the rollback put it back.
    assert len(issue_world.calls.of("create_invoice_journal_entry")) == 1
    assert await invoice_status(session, draft["id"]) == ("draft", None)
    assert issue_world.calls.of("upload_document") == []

  async def test_books_links_archives_records_delivery_and_emits_invoice_sent(
    self, session: AsyncSession, issue_world: IssueWorld, company: UUID, user: User
  ) -> None:
    je = await posted(session, company, user)
    issue_world.journal = {"id": je}
    draft = await issue_world.draft()
    result = await issue_world.issue(draft)
    assert (result.ok, result.journal_entry_id, result.partial_failures) == (True, je, [])
    [(company_id, user_id, invoice, entity_type, customer_name, _options)] = issue_world.calls.of("create_invoice_journal_entry")
    assert (company_id, user_id, invoice["id"], entity_type, customer_name) == (company, user.id, draft["id"], "enskild_firma", "Test AB")
    assert issue_world.calls.of("create_schedules")
    assert len(issue_world.calls.of("upload_document")) == 1
    assert issue_world.calls.of("record_manual_invoice_delivery") == [({"company_id": company, "user_id": user.id, "invoice_id": draft["id"]},)]
    assert await invoice_status(session, draft["id"]) == ("sent", je)
    assert "invoice.sent" in issue_world.emitted

  async def test_marks_sent_without_booking_under_deferred_booking(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    draft = await issue_world.draft()
    result = await issue_world.issue(draft, {**SETTINGS, "defer_invoice_booking": True})
    assert (result.ok, result.journal_entry_id, result.partial_failures) == (True, None, [])
    assert issue_world.calls.of("create_invoice_journal_entry") == []
    assert len(issue_world.calls.of("upload_document")) == 1
    assert len(issue_world.calls.of("record_manual_invoice_delivery")) == 1
    assert await invoice_status(session, draft["id"]) == ("sent", None)

  async def test_surfaces_pdf_archive_failures_as_partial_failures(self, session: AsyncSession, issue_world: IssueWorld, company: UUID, user: User) -> None:
    je = await posted(session, company, user)
    issue_world.journal = {"id": je}
    issue_world.upload_error = RuntimeError("Storage offline")
    result = await issue_world.issue(await issue_world.draft())
    assert result.ok is True
    assert result.journal_entry_id == je
    assert [f.step for f in result.partial_failures] == ["pdf_archive"]


class TestMarkInvoiceSentAndBook:
  async def test_never_issues_an_invoice_without_a_customer_whichever_path_calls_it(
    self, session: AsyncSession, issue_world: IssueWorld, company: UUID, user: User
  ) -> None:
    draft = await issue_world.draft(customer_id=None)
    result = await mark_invoice_sent_and_book(session, company_id=company, user_id=user.id, invoice=draft, settings=SETTINGS)
    assert (result.ok, result.error_code) == (False, "INVOICE_CUSTOMER_MISSING")
    assert await invoice_status(session, draft["id"]) == ("draft", None)
    assert issue_world.calls.of("create_invoice_journal_entry") == []


class TestArchiveIssuedInvoicePdf:
  """The real renderer runs; the template's render call is observed for the props it gets (the TS's InvoicePDF mock)."""

  @pytest.fixture
  def rendered(self, monkeypatch: pytest.MonkeyPatch, issue_world: IssueWorld) -> list[Any]:
    monkeypatch.setattr(issue_and_book, "render_invoice_pdf_buffer", render_invoice_pdf.render_invoice_pdf_buffer)
    props: list[Any] = []
    real = render_invoice_pdf.pdf_template.render_invoice_pdf_document

    def spy(p: Any) -> bytes:
      props.append(p)
      return real(p)

    monkeypatch.setattr(render_invoice_pdf.pdf_template, "render_invoice_pdf_document", spy)
    return props

  async def archive(self, session: AsyncSession, company: UUID, user: User, invoice: dict[str, Any]) -> Any:
    return await archive_issued_invoice_pdf(session, company_id=company, user_id=user.id, invoice=invoice, settings=SETTINGS, journal_entry_id="je-1")

  async def test_archives_the_payment_link_qr_with_the_markera_som_skickad_pdf(
    self, session: AsyncSession, company: UUID, user: User, issue_world: IssueWorld, rendered: list[Any]
  ) -> None:
    # The fixture's bankgiro has a wrong check digit and there is no Swish, so auto reaches the payment link.
    draft = await issue_world.draft(payment_link_url="https://pay.example.test/inv-1")
    assert await self.archive(session, company, user, draft) is None
    [props] = rendered
    assert props.invoice["status"] == "sent"
    assert props.payment_qr is not None
    assert props.payment_qr.kind == "payment_link"
    assert (props.payment_qr.image_data_url or "").startswith("data:image/png;base64,")
    assert len(issue_world.calls.of("upload_document")) == 1

  async def test_passes_no_qr_when_nothing_on_the_invoice_can_carry_one(
    self, session: AsyncSession, company: UUID, user: User, issue_world: IssueWorld, rendered: list[Any]
  ) -> None:
    await self.archive(session, company, user, await issue_world.draft())
    [props] = rendered
    assert props.payment_qr is None


# ============================================================
# issue-credit-note.test.ts
# ============================================================


class CreditWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.calls = Calls()
    self.journal: Any = None
    self.emitted: list[Any] = []

    async def create_credit_note_journal_entry(_session: AsyncSession, *args: Any) -> Any:
      self.calls.add("create_credit_note_journal_entry", *args)
      if isinstance(self.journal, Exception):
        raise self.journal
      return self.journal

    class Cancelled:
      cancelled_schedules = 1
      reversed_entries = 0
      failed_reversals = 0

    async def cancel_schedules_for_source(_session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
      self.calls.add("cancel_schedules_for_source", *args, kwargs)
      return Cancelled()

    monkeypatch.setattr(issue_credit_note, "create_credit_note_journal_entry", create_credit_note_journal_entry)
    monkeypatch.setattr(issue_credit_note, "cancel_schedules_for_source", cancel_schedules_for_source)
    real_emit = event_bus.emit

    async def emit(evt: Any, **kwargs: Any) -> Any:
      self.emitted.append(evt)
      return await real_emit(evt, **kwargs)

    monkeypatch.setattr(event_bus, "emit", emit)

  async def seed(self, *, original_status: str = "sent", original_journal: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    customer = await insert_customer(self.session, self.company, self.user.id, "Testkund")
    original = await insert_invoice(
      self.session, self.company, self.user.id, status=original_status, invoice_number="F-100", customer_id=customer, journal_entry_id=original_journal
    )
    credit = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      status="sent",
      invoice_number="KR-F-100",
      customer_id=customer,
      credited_invoice_id=original,
      invoice_date=date(2026, 7, 14),
      subtotal=Decimal(-1000),
      vat_amount=Decimal(-250),
      total=Decimal(-1250),
    )
    credit_note = {
      "id": str(credit),
      "invoice_number": "KR-F-100",
      "invoice_date": "2026-07-14",
      "status": "draft",
      "credited_invoice_id": str(original),
      "subtotal": -1000,
      "vat_amount": -250,
      "total": -1250,
      "journal_entry_id": None,
      "customer": {"name": "Testkund"},
    }
    return credit_note, {"id": str(original), "invoice_number": "F-100", "status": original_status}

  async def issue(self, credit_note: dict[str, Any], original: dict[str, Any], accounting_method: str) -> issue_credit_note.IssueCreditNoteResult:
    return await issue_credit_note.issue_credit_note(
      self.session,
      company_id=self.company,
      user_id=self.user.id,
      credit_note=credit_note,
      original_invoice=original,
      entity_type="enskild_firma",
      accounting_method=accounting_method,
      defer_invoice_booking=False,
    )


@pytest.fixture
def credit_world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> CreditWorld:
  return CreditWorld(session, company, user, monkeypatch)


class TestIssueCreditNote:
  async def test_books_an_accrual_credit_note_links_it_cancels_accruals_and_marks_the_original(
    self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld
  ) -> None:
    original_je = await posted(session, company, user, voucher_number=42)
    credit_note, original = await credit_world.seed(original_journal=original_je)
    credit_je = await posted(session, company, user)
    credit_world.journal = {"id": credit_je}
    result = await credit_world.issue(credit_note, {**original, "journal_entry_id": original_je}, "accrual")
    assert (result.complete, result.journal_entry_id, result.journal_entry_required, result.repair_required, result.failures) == (
      True,
      credit_je,
      True,
      False,
      [],
    )
    [(company_id, user_id, issued, entity_type, customer_name, voucher_ref, posting, options)] = credit_world.calls.of("create_credit_note_journal_entry")
    assert (company_id, user_id, issued["id"], issued["status"], entity_type, customer_name, voucher_ref) == (
      company,
      user.id,
      credit_note["id"],
      "sent",
      "enskild_firma",
      "Testkund",
      "A-42",
    )
    assert posting()["linkBasis"]["link_basis"] == "user_created"
    assert options == {"deductionBookedSek": None}
    assert credit_world.calls.of("cancel_schedules_for_source") == [(company, user.id, {"invoice_id": original["id"], "reversal_date": "2026-07-14"})]
    assert await invoice_status(session, credit_note["id"]) == ("sent", credit_je)
    assert (await invoice_status(session, original["id"]))[0] == "credited"
    assert any(getattr(e, "type", None) == "credit_note.created" for e in credit_world.emitted)

  async def test_marks_and_emits_a_cash_method_credit_note_without_a_journal_entry(self, session: AsyncSession, credit_world: CreditWorld) -> None:
    credit_note, original = await credit_world.seed()
    result = await credit_world.issue(credit_note, original, "cash")
    assert (result.complete, result.journal_entry_id, result.journal_entry_required, result.repair_required, result.failures) == (True, None, False, False, [])
    assert credit_world.calls.of("create_credit_note_journal_entry") == []
    assert credit_world.calls.of("cancel_schedules_for_source") == []
    assert (await invoice_status(session, original["id"]))[0] == "credited"

  async def test_does_not_cancel_accrual_schedules_when_the_credit_journal_entry_fails(self, credit_world: CreditWorld) -> None:
    credit_note, original = await credit_world.seed()
    credit_world.journal = RuntimeError("Perioden är låst")
    result = await credit_world.issue(credit_note, original, "accrual")
    assert result.journal_entry_id is None
    assert result.complete is False
    assert result.failures == [CreditNoteIssueFailure(step="journal_entry", reason="Perioden är låst")]
    assert credit_world.calls.of("cancel_schedules_for_source") == []

  async def test_books_a_paid_cash_method_original_before_marking_it_credited(
    self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld
  ) -> None:
    credit_note, original = await credit_world.seed(original_status="paid")
    credit_je = await posted(session, company, user)
    credit_world.journal = {"id": credit_je}
    result = await credit_world.issue(credit_note, {**original, "paid_at": "2026-07-01T00:00:00Z"}, "cash")
    assert result.complete is True
    assert result.journal_entry_id == credit_je
    assert len(credit_world.calls.of("create_credit_note_journal_entry")) == 1
    assert credit_world.calls.of("cancel_schedules_for_source") == []

  async def test_detects_when_cash_method_credit_notes_need_a_reversal_voucher(self) -> None:
    original = {"id": "invoice-1", "invoice_number": "F-100", "status": "sent"}
    assert credit_note_needs_journal_entry("cash", original) is False
    assert credit_note_needs_journal_entry("cash", {**original, "status": "paid"}) is True
    assert credit_note_needs_journal_entry("cash", {**original, "paid_amount": 100}) is True
    assert credit_note_needs_journal_entry("accrual", original) is True

  async def test_reuses_the_posted_voucher_that_wins_a_concurrent_create_race(
    self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    credit_note, original = await credit_world.seed()
    winner: list[str] = []
    real_voucher_ref = issue_credit_note._original_voucher_ref

    async def concurrent_post(*args: Any) -> Any:
      # Between this request's existence check and its create, the concurrent request posts its verifikat for the
      # credit note (committed on its own, outside this create's savepoint); this create then conflicts.
      winner.append(await posted(session, company, user, source_type="credit_note", source_id=credit_note["id"]))
      return await real_voucher_ref(*args)

    monkeypatch.setattr(issue_credit_note, "_original_voucher_ref", concurrent_post)
    credit_world.journal = RuntimeError("duplicate source")
    result = await credit_world.issue(credit_note, original, "accrual")
    assert result.complete is True
    assert result.journal_entry_id == winner[0]
    assert result.failures == []
