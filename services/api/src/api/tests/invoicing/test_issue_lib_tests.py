"""Ports of src/lib/invoices/__tests__/issue-and-book-invoice.test.ts (52) and issue-credit-note.test.ts (22): the
issue paths without an email (api.invoices.issue_and_book) and the credit-note issuance (api.invoices.issue_credit_note).

The TS mocked the numbering, the PDF renderer, the journal writers, the accrual service, the document upload, the manual
delivery, the settlement, the period lock, the Bokför step and the payout's booked share; those stay fakes here, patched on
the module that calls them. The invoice rows, the status CAS, the draft restore, the verifikat link and the voucher lookups
run against real rows of the company, so a queued `{ data: [{ id }] }` is a row the statement finds and
`findCalls('invoices', 'update')` reads the row's state.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any, get_args
from uuid import UUID

import pytest
from api.bookkeeping.booking_mode import credit_note_needs_journal_entry
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import AccountsNotInChartError
from api.common.shared_types import VatTreatment
from api.events.bus import event_bus
from api.invoices import issue_and_book, issue_credit_note, render_invoice_pdf, settle_invoice_payment
from api.invoices.book_service import Outcome
from api.invoices.issue_and_book import (
  IssueRefusal,
  archive_issued_invoice_pdf,
  email_refusal,
  issuable,
  issue_and_book_invoice,
  lacks_moms_ruta,
  mark_invoice_sent_and_book,
)
from api.invoices.issue_credit_note import CreditNoteIssueFailure, credit_issue_failure_code, mark_original_invoice_credited
from api.invoices.numbering import InvoiceNumberSeriesBehindError
from api.invoices.rot_rut_payout_recognition import DeductionShareBooked
from api.models.user import User
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SETTINGS: dict[str, Any] = {
  "entity_type": "enskild_firma",
  "company_name": "Test Firma",
  "org_number": "199001011234",
  "address_line1": "Testgatan 1",
  "address_line2": None,
  "postal_code": "111 22",
  "city": "Stockholm",
  "country": "SE",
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
    self.order: list[str] = []

  def add(self, name: str, *args: Any) -> None:
    self.order.append(name)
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


async def whole_invoice(session: AsyncSession, invoice_id: Any) -> dict[str, Any]:
  return await invoice_row(session, UUID(str(invoice_id)))


async def invoice_status(session: AsyncSession, invoice_id: Any) -> tuple[str, str | None]:
  row = (await session.execute(text("SELECT status, journal_entry_id::text AS je FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
  return row.status, row.je


# ============================================================
# issue-and-book-invoice.test.ts
# ============================================================


REGISTERED = make_company_settings(bankgiro="123-4567", vat_registered=True, vat_number="SE556677889901")
NO_ACCOUNT = make_company_settings(
  bankgiro=None, plusgiro=None, iban=None, bank_name=None, clearing_number=None, account_number=None, vat_registered=False, vat_number=None
)
NO_ADDRESS: dict[str, Any] = {"address_line1": None, "address_line2": None, "postal_code": None, "city": None}


class TestIssuable:
  def test_passes_an_ordinary_draft(self) -> None:
    assert issuable(make_invoice(status="draft", total=1250), REGISTERED) is None

  def test_refuses_a_credit_note_without_a_link_it_has_no_original_to_name(self) -> None:
    refusal = issuable(make_invoice(status="draft", total=-1250, credited_invoice_id=None), REGISTERED)
    assert refusal == IssueRefusal("INVOICE_CREDIT_NOTE_NOT_ISSUABLE")

  def test_refuses_a_company_with_no_payment_account_naming_the_currency(self) -> None:
    refusal = issuable(make_invoice(status="draft", total=1250, currency="SEK"), NO_ACCOUNT)
    assert refusal == IssueRefusal("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", {"currency": "SEK"})

  def test_refuses_a_registered_company_with_no_vat_number(self) -> None:
    assert issuable(make_invoice(status="draft", total=1250), {**REGISTERED, "vat_number": None}) == IssueRefusal("INVOICE_SEND_VAT_NUMBER_MISSING")

  def test_reads_the_frozen_payee_an_account_on_the_invoice_counts(self) -> None:
    assert issuable(make_invoice(status="draft", total=1250, payment_details={"bankgiro": "123-4567"}), NO_ACCOUNT) is None


def full_draft(**overrides: Any) -> dict[str, Any]:
  return make_invoice(**{"status": "draft", "total": 12500, "customer": make_customer(), **overrides})


class TestIssuableSellerAndBuyerNameAndAddress:
  """crm#2080: a faktura to a business names its seller and buyer with name and address (ML 17 kap 24 § p.5-6). A förenklad
  faktura may leave them out (26-28 §§): at most 4 000 kr including moms, or a seller outside the VAT register at any amount,
  never where the buyer in another EU country pays the VAT. A sale to a private person needs neither unless it is
  construction work (10-11 §§)."""

  def test_refuses_a_seller_without_an_address_on_a_full_faktura(self) -> None:
    assert issuable(full_draft(), {**REGISTERED, **NO_ADDRESS}) == IssueRefusal("INVOICE_SEND_SELLER_ADDRESS_MISSING")

  def test_refuses_a_seller_without_a_name_on_a_full_faktura(self) -> None:
    assert issuable(full_draft(), {**REGISTERED, "company_name": "  "}) == IssueRefusal("INVOICE_SEND_SELLER_ADDRESS_MISSING")

  def test_passes_a_forenklad_faktura_without_the_seller_address_its_organisationsnummer_identifies_it(self) -> None:
    assert issuable(full_draft(total=1000), {**REGISTERED, **NO_ADDRESS}) is None

  def test_refuses_a_buyer_without_an_address_over_4_000_kr_including_moms(self) -> None:
    assert issuable(full_draft(customer=make_customer(**NO_ADDRESS)), REGISTERED) == IssueRefusal("INVOICE_SEND_BUYER_ADDRESS_MISSING")

  def test_refuses_a_buyer_with_a_street_but_no_postal_code_or_town(self) -> None:
    street_only = make_customer(**{**NO_ADDRESS, "address_line1": "Storgatan 1"})
    assert issuable(full_draft(customer=street_only), REGISTERED) == IssueRefusal("INVOICE_SEND_BUYER_ADDRESS_MISSING")

  def test_passes_a_buyer_and_a_seller_with_a_postal_code_and_a_town_but_no_street(self) -> None:
    place_only = {**NO_ADDRESS, "postal_code": "111 22", "city": "Stockholm"}
    assert issuable(full_draft(customer=make_customer(**place_only)), {**REGISTERED, **place_only}) is None

  def test_passes_a_buyer_without_an_address_at_4_000_kr_a_forenklad_faktura(self) -> None:
    assert issuable(full_draft(total=4000, customer=make_customer(**NO_ADDRESS)), REGISTERED) is None

  def test_refuses_a_buyer_without_an_address_on_an_eu_sale_under_4_000_kr(self) -> None:
    eu_buyer = make_customer(**NO_ADDRESS, customer_type="eu_business", country="DE")
    refusal = issuable(full_draft(total=1000, vat_treatment="reverse_charge", customer=eu_buyer), REGISTERED)
    assert refusal == IssueRefusal("INVOICE_SEND_BUYER_ADDRESS_MISSING")

  def test_passes_a_domestic_reverse_charge_sale_under_4_000_kr_without_the_buyer_address(self) -> None:
    # 27 § excludes only an EU buyer.
    invoice = full_draft(total=1000, vat_treatment="reverse_charge_domestic", customer=make_customer(**NO_ADDRESS))
    assert issuable(invoice, REGISTERED) is None

  def test_passes_a_sale_to_a_private_person_without_either_address(self) -> None:
    private_person = make_customer(**NO_ADDRESS, customer_type="individual")
    assert issuable(full_draft(customer=private_person, items=[]), {**REGISTERED, **NO_ADDRESS}) is None

  def test_passes_an_exempt_supply_without_vat_17_kap_12_frees_it_from_the_invoice(self) -> None:
    rent = full_draft(total=15000, vat_amount=0, customer=make_customer(**NO_ADDRESS), items=[{"vat_rate": 0, "line_type": "product"}])
    assert issuable(rent, REGISTERED) is None

  def test_refuses_construction_work_for_a_private_person_over_4_000_kr_without_the_buyer_address(self) -> None:
    private_person = make_customer(**NO_ADDRESS, customer_type="individual")
    rot = full_draft(customer=private_person, items=[{"deduction_type": "rot"}])
    assert issuable(rot, REGISTERED) == IssueRefusal("INVOICE_SEND_BUYER_ADDRESS_MISSING")

  def test_measures_a_foreign_invoice_in_kronor(self) -> None:
    eur = {
      "currency": "EUR",
      "exchange_rate": Decimal("11.5"),
      "payment_details": {"iban": "DE89370400440532013000"},
      "customer": make_customer(**NO_ADDRESS),
    }
    assert issuable(full_draft(**eur, total=500), REGISTERED) == IssueRefusal("INVOICE_SEND_BUYER_ADDRESS_MISSING")
    assert issuable(full_draft(**eur, total=300), REGISTERED) is None

  def test_passes_a_buyer_without_an_address_at_a_seller_outside_the_vat_register_at_any_amount(self) -> None:
    momsfri = {**REGISTERED, "vat_registered": False, "vat_number": None}
    assert issuable(full_draft(total=50000, vat_treatment="exempt", customer=make_customer(**NO_ADDRESS)), momsfri) is None

  def test_asks_nothing_of_a_quote_a_proforma_or_a_foljesedel(self) -> None:
    for document_type in ("quote", "proforma", "delivery_note"):
      assert issuable(full_draft(document_type=document_type, customer=make_customer(**NO_ADDRESS)), {**REGISTERED, **NO_ADDRESS}) is None, document_type


class TestEmailRefusal:
  def test_refuses_a_foljesedel_only_that(self) -> None:
    assert email_refusal({"document_type": "delivery_note"}) == IssueRefusal("INVOICE_SEND_DELIVERY_NOTE")
    for document_type in ("invoice", "proforma", "quote"):
      assert email_refusal({"document_type": document_type}) is None, document_type


MOMSFRI_SALE: dict[str, Any] = {"vat_treatment": "exempt", "moms_ruta": None, "vat_amount": 0}
SELLERS: tuple[dict[str, Any], ...] = ({"vat_registered": True}, {"vat_registered": False})
IN_THE_REGISTER, OUTSIDE_THE_REGISTER = SELLERS

# Whether a sale of the treatment states a ruta. A new treatment fails test_covers_every_vat_treatment until it is here (the
# TS's Record would not compile).
STATES_A_RUTA: dict[str, bool] = {
  "standard_25": True,
  "reduced_12": True,
  "reduced_6": True,
  "reverse_charge": True,
  "reverse_charge_domestic": True,
  "export": True,
  "exempt": False,
  "outside_scope": False,
}


class TestLacksMomsRuta:
  def test_covers_every_vat_treatment(self) -> None:
    assert set(STATES_A_RUTA) == set(get_args(VatTreatment.__value__))

  def test_is_false_for_a_momsfri_sale_a_seller_outside_the_vat_register_exempt_no_vat(self) -> None:
    assert lacks_moms_ruta(MOMSFRI_SALE, OUTSIDE_THE_REGISTER) is False

  def test_is_false_for_any_row_with_a_ruta_whoever_sells(self) -> None:
    for seller in SELLERS:
      assert lacks_moms_ruta({**MOMSFRI_SALE, "moms_ruta": "05", "vat_treatment": "standard_25"}, seller) is False

  def test_is_true_for_an_exempt_row_at_a_registered_seller_the_treatment_of_a_0_percent_import_is_a_guess(self) -> None:
    assert lacks_moms_ruta(MOMSFRI_SALE, IN_THE_REGISTER) is True

  def test_is_true_for_an_exempt_row_with_vat_on_it_whoever_sells(self) -> None:
    for seller in SELLERS:
      assert lacks_moms_ruta({**MOMSFRI_SALE, "vat_amount": 152}, seller) is True

  def test_is_true_for_a_row_read_without_its_vat(self) -> None:
    row = {key: value for key, value in MOMSFRI_SALE.items() if key != "vat_amount"}
    assert lacks_moms_ruta(row, OUTSIDE_THE_REGISTER) is True

  def test_is_false_for_an_outside_scope_row_without_vat_whoever_sells(self) -> None:
    # No supply in Sweden, no ruta.
    for seller in SELLERS:
      assert lacks_moms_ruta({**MOMSFRI_SALE, "vat_treatment": "outside_scope"}, seller) is False

  def test_is_true_for_an_outside_scope_row_with_vat_on_it(self) -> None:
    assert lacks_moms_ruta({**MOMSFRI_SALE, "vat_treatment": "outside_scope", "vat_amount": 25}, IN_THE_REGISTER) is True

  @pytest.mark.parametrize("treatment", [treatment for treatment, states in STATES_A_RUTA.items() if states])
  def test_is_true_for_a_treatment_which_states_one_whoever_sells(self, treatment: str) -> None:
    for seller in SELLERS:
      assert lacks_moms_ruta({**MOMSFRI_SALE, "vat_treatment": treatment}, seller) is True


class IssueWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.calls = Calls()
    self.number_error: Exception | None = None
    self.journal: Any = None
    self.upload_error: Exception | None = None
    self.settled: dict[str, Any] | None = None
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

    async def settle(_session: AsyncSession, company_id: Any, user_id: Any, **kwargs: Any) -> Any:
      self.calls.add("settle_invoice_payment", company_id, user_id, kwargs)
      return self.settled

    monkeypatch.setattr(settle_invoice_payment, "settle_invoice_payment", settle)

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
      address = {"address_line1": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm", "country": "SE"}
      columns = {"customer_type": "swedish_business", **address, **overrides.pop("customer_columns", {})}
      customer_id = await insert_customer(self.session, self.company, self.user.id, **columns)
    invoice_number = overrides.pop("invoice_number", "F-2026010")
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, status="draft", invoice_number=invoice_number, customer_id=customer_id)
    customer = None
    if customer_id is not None:
      customer = pg_row((await self.session.execute(text("SELECT * FROM customers WHERE id = :id"), {"id": customer_id})).mappings().one())
    return {**pg_row(await invoice_row(self.session, invoice_id)), "customer": customer, "items": [], **overrides}

  async def issue(self, invoice: dict[str, Any], settings: dict[str, Any] = SETTINGS, **kwargs: Any) -> issue_and_book.IssueResult:
    return await issue_and_book_invoice(self.session, company_id=self.company, user_id=self.user.id, invoice=invoice, settings=settings, **kwargs)


@pytest.fixture
def issue_world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> IssueWorld:
  return IssueWorld(session, company, user, monkeypatch)


@pytest.mark.asyncio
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

  async def test_rejects_a_buyer_without_an_address_before_number_allocation(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    # crm#2080: the reporter's flow, a buyer with only a name on a 12 500 kr faktura.
    draft = await issue_world.draft(invoice_number=None, customer_columns=NO_ADDRESS)
    result = await issue_world.issue(draft)
    assert (result.ok, result.error_code) == (False, "INVOICE_SEND_BUYER_ADDRESS_MISSING")
    assert issue_world.calls.order == []
    assert await invoice_status(session, draft["id"]) == ("draft", None)

  async def test_rejects_a_company_without_an_address_before_number_allocation(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    draft = await issue_world.draft(invoice_number=None)
    result = await issue_world.issue(draft, {**SETTINGS, "address_line1": None, "postal_code": None, "city": None})
    assert (result.ok, result.error_code) == (False, "INVOICE_SEND_SELLER_ADDRESS_MISSING")
    assert issue_world.calls.order == []
    assert await invoice_status(session, draft["id"]) == ("draft", None)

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

  async def test_answers_a_series_that_is_behind_with_its_own_code_sentence_and_numbers(self, issue_world: IssueWorld) -> None:
    series = {"prefix": "", "highest_number": 1002, "first_allowed": 1003}
    behind = InvoiceNumberSeriesBehindError(series)
    issue_world.number_error = behind
    result = await issue_world.issue(await issue_world.draft())
    assert (result.ok, result.error_code, result.details) == (False, "INVOICE_NUMBER_SERIES_BEHIND", series)
    assert (result.message_sv, result.message_en) == (behind.message, behind.message_en)
    assert issue_world.calls.of("create_invoice_journal_entry") == []

  async def test_returns_mark_sent_race_when_another_request_flipped_the_draft_first(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    draft = await issue_world.draft()
    await session.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :id"), {"id": draft["id"]})
    result = await issue_world.issue(draft)
    assert (result.ok, result.error_code) == (False, "INVOICE_MARK_SENT_RACE")
    assert issue_world.calls.of("create_invoice_journal_entry") == []
    assert issue_world.calls.of("upload_document") == []

  async def test_restores_the_draft_and_fails_closed_when_the_journal_entry_cannot_be_created(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    refusal = RuntimeError("Period locked")
    issue_world.journal = refusal
    draft = await issue_world.draft()
    result = await issue_world.issue(draft)
    assert (result.ok, result.error_code) == (False, "INVOICE_MARK_SENT_BOOK_FAILED")
    # The engine's refusal and its Swedish reason reach the door, so it can answer with the engine's own code (v1, MCP).
    assert result.booking_error is refusal
    assert isinstance(result.reason, str)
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
    [(company_id, user_id, invoice, entity_type, customer_name, options)] = issue_world.calls.of("create_invoice_journal_entry")
    assert (company_id, user_id, invoice["id"], entity_type, customer_name) == (company, user.id, draft["id"], "enskild_firma", "Test AB")
    # What the door saw, for the posting port.
    assert list(options) == ["posting"]
    assert options["posting"]()["link_basis"]["link_basis"] == "user_created"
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


CUSTOM_LINES = [
  {"account_number": "1510", "debit_amount": 1250, "credit_amount": 0},
  {"account_number": "3001", "debit_amount": 0, "credit_amount": 1250},
]


@pytest.mark.asyncio
class TestIssueAndBookInvoiceKontantfaktura:
  """crm#1281: a kontantfaktura is paid at issue."""

  async def paid_draft(self, world: IssueWorld, **overrides: Any) -> dict[str, Any]:
    return await world.draft(**{"invoice_date": "2026-10-17", "total": 1250, "remaining_amount": 1250, "paid_amount": None, **overrides})

  async def settles(self, world: IssueWorld) -> str:
    """The settlement's answer: the whole invoice paid on its cash verifikat."""
    entry = await posted(world.session, world.company, world.user)
    world.settled = {
      "ok": True,
      "newStatus": "paid",
      "newPaidAmount": 1250,
      "newRemaining": 0,
      "journalEntryId": entry,
      "paidAt": "2026-10-17T12:00:00.000Z",
    }
    return entry

  async def insert_stores(self, world: IssueWorld, *account_maps: dict[str, Any]) -> None:
    for index, account_map in enumerate(account_maps):
      await world.session.execute(
        text("""
          INSERT INTO webshop_store_settings (company_id, user_id, platform, store_scope, payment_method_account_map)
          VALUES (:c, :u, 'shopify', :s, CAST(:m AS jsonb))
        """),
        {"c": world.company, "u": world.user.id, "s": f"store-{index}", "m": json.dumps(account_map)},
      )

  @pytest.mark.parametrize("method", ["accrual", "cash"])
  async def test_books_no_registration_and_settles_the_whole_invoice_on_its_date_with_the_receipt_on_that_voucher(
    self, issue_world: IssueWorld, company: UUID, user: User, method: str
  ) -> None:
    entry = await self.settles(issue_world)
    draft = await self.paid_draft(issue_world)
    result = await issue_world.issue(draft, {**SETTINGS, "accounting_method": method}, paid_at_issue="1940")
    assert (result.ok, result.journal_entry_id, result.partial_failures) == (True, entry, [])
    # Never a 1510 registration entry: the payment's cash entry is the one verifikat.
    assert issue_world.calls.of("create_invoice_journal_entry") == []
    assert issue_world.calls.of("create_schedules") == []
    [(company_id, user_id, settlement)] = issue_world.calls.of("settle_invoice_payment")
    assert (company_id, user_id) == (company, user.id)
    invoice = settlement.pop("invoice")
    assert (invoice["id"], invoice["status"]) == (draft["id"], "sent")
    assert settlement == {
      "payment_amount_in_invoice_currency": 1250,
      "payment_date": "2026-10-17",
      "accounting_method": method,
      "entity_type": "enskild_firma",
      "settlement_account_number": "1940",
      "payment_source": "manual",
      "recognize_sale_at_payment": True,
    }
    # The archived underlag is the receipt (BETALD), linked to the cash voucher.
    [(rendered,)] = issue_world.calls.of("render")
    assert (rendered["invoice"]["status"], rendered["invoice"]["remaining_amount"]) == ("paid", 0)
    [(upload_user, upload_company, _file, metadata)] = [args[1:] for args in issue_world.calls.of("upload_document")]
    assert (upload_user, upload_company, metadata["journal_entry_id"]) == (user.id, company, entry)
    assert len(issue_world.calls.of("record_manual_invoice_delivery")) == 1

  @pytest.mark.parametrize(
    ("reason", "overrides", "custom_lines"),
    [
      ("not_invoice", {"document_type": "proforma"}, None),
      ("credit_note", {"credited_invoice_id": "inv-0"}, None),
      ("self_billed", {"is_self_billed": True}, None),
      ("periodisering", {"items": [{"accrual_period_start": "2026-11-01", "accrual_period_end": "2027-10-31"}]}, None),
      ("custom_lines", {}, CUSTOM_LINES),
      ("dated_ahead", {"invoice_date": "2099-01-01"}, None),
    ],
  )
  async def test_refuses_before_anything_changes(
    self, session: AsyncSession, issue_world: IssueWorld, reason: str, overrides: dict[str, Any], custom_lines: list[dict[str, Any]] | None
  ) -> None:
    # The one refusal every door gets: checked before the payee is frozen or a number taken.
    draft = await self.paid_draft(issue_world, **overrides)
    before = await whole_invoice(session, draft["id"])
    result = await issue_world.issue(draft, custom_lines=custom_lines, paid_at_issue="1940")
    assert (result.ok, result.error_code, result.details) == (False, "INVOICE_PAID_AT_ISSUE_NOT_ALLOWED", {"reason": reason})
    assert issue_world.calls.order == []
    assert await whole_invoice(session, draft["id"]) == before

  async def test_pays_it_to_1686_without_reading_the_stores(self, session: AsyncSession, issue_world: IssueWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    # crm#2324: card and Klarna money is a claim on the provider until the payout, not 19xx.
    entry = await self.settles(issue_world)
    draft = await self.paid_draft(issue_world)
    with failing_reads(session, monkeypatch, "webshop_store_settings") as store_reads:
      result = await issue_world.issue(draft, paid_at_issue="1686")
    assert (result.ok, result.journal_entry_id, result.partial_failures) == (True, entry, [])
    assert store_reads == []
    [(_company, _user, settlement)] = issue_world.calls.of("settle_invoice_payment")
    assert (settlement["settlement_account_number"], settlement["recognize_sale_at_payment"]) == ("1686", True)

  async def test_pays_it_to_an_account_a_store_books_a_payment_method_to_such_as_an_own_1517_for_klarna(self, issue_world: IssueWorld) -> None:
    await self.insert_stores(
      issue_world,
      {"klarna": {"mode": "book", "account": "1517"}, "swish": {"mode": "book", "account": "1930"}},
      {"bacs": {"mode": "invoice"}},
    )
    entry = await self.settles(issue_world)
    result = await issue_world.issue(await self.paid_draft(issue_world), paid_at_issue="1517")
    assert (result.ok, result.journal_entry_id, result.partial_failures) == (True, entry, [])
    [(_company, _user, settlement)] = issue_world.calls.of("settle_invoice_payment")
    assert settlement["settlement_account_number"] == "1517"

  @pytest.mark.parametrize(
    "account",
    [
      pytest.param("3001", id="a revenue account"),
      pytest.param("1510", id="the kundfordran a kontantfaktura never has"),
      pytest.param("1518", id="a provider-looking account no store books to"),
    ],
  )
  async def test_refuses_an_account_before_anything_changes(self, session: AsyncSession, issue_world: IssueWorld, account: str) -> None:
    await self.insert_stores(issue_world, {"klarna": {"mode": "book", "account": "1517"}})
    draft = await self.paid_draft(issue_world)
    before = await whole_invoice(session, draft["id"])
    result = await issue_world.issue(draft, paid_at_issue=account)
    assert (result.ok, result.error_code) == (False, "INVOICE_PAID_AT_ISSUE_ACCOUNT_NOT_ALLOWED")
    assert result.details == {"account_number": account, "provider_accounts": ["1517"]}
    assert issue_world.calls.order == []
    assert await whole_invoice(session, draft["id"]) == before

  async def test_restores_the_draft_and_answers_with_the_refusal_when_the_payment_cannot_be_booked(
    self, session: AsyncSession, issue_world: IssueWorld
  ) -> None:
    issue_world.settled = {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {"paymentDate": "2026-10-17"}}
    draft = await self.paid_draft(issue_world)
    result = await issue_world.issue(draft, paid_at_issue="1940")
    assert (result.ok, result.error_code, result.details) == (False, "INVOICE_PAID_NO_FISCAL_PERIOD", None)
    # The CAS flipped it to sent (the settlement ran) and the rollback put it back.
    assert len(issue_world.calls.of("settle_invoice_payment")) == 1
    assert await invoice_status(session, draft["id"]) == ("draft", None)
    # Nothing reaches the customer for a sale the ledger does not have.
    assert issue_world.calls.of("upload_document") == []
    assert issue_world.calls.of("record_manual_invoice_delivery") == []

  async def test_hands_the_engines_refusal_a_payment_account_outside_the_chart_to_the_door(self, session: AsyncSession, issue_world: IssueWorld) -> None:
    refusal = AccountsNotInChartError(["1940"])
    issue_world.settled = {"ok": False, "code": "BOOKKEEPING_ERROR", "error": refusal}
    draft = await self.paid_draft(issue_world)
    result = await issue_world.issue(draft, paid_at_issue="1940")
    assert (result.ok, result.error_code) == (False, "INVOICE_MARK_SENT_BOOK_FAILED")
    assert result.booking_error is refusal
    assert isinstance(result.reason, str)
    assert await invoice_status(session, draft["id"]) == ("draft", None)


@pytest.mark.asyncio
class TestMarkInvoiceSentAndBook:
  async def test_never_issues_an_invoice_without_a_customer_whichever_path_calls_it(
    self, session: AsyncSession, issue_world: IssueWorld, company: UUID, user: User
  ) -> None:
    draft = await issue_world.draft(customer_id=None)
    result = await mark_invoice_sent_and_book(session, company_id=company, user_id=user.id, invoice=draft, settings=SETTINGS)
    assert (result.ok, result.error_code) == (False, "INVOICE_CUSTOMER_MISSING")
    assert await invoice_status(session, draft["id"]) == ("draft", None)
    assert issue_world.calls.of("create_invoice_journal_entry") == []


@pytest.mark.asyncio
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
    self.lock: dict[str, Any] = {"locked": False, "fiscal_period_id": "fp-1"}
    self.booked = Outcome(ok=False, code="INVOICE_NOT_FOUND")
    self.during_booking: Callable[[], Awaitable[None]] | None = None
    self.share = DeductionShareBooked()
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

    async def check_period_lock(_session: AsyncSession, company_id: Any, on: str) -> dict[str, Any]:
      self.calls.add("check_period_lock", company_id, on)
      return self.lock

    async def book_invoice(_session: AsyncSession, **kwargs: Any) -> Outcome:
      self.calls.add("book_invoice", kwargs)
      if self.during_booking is not None:
        await self.during_booking()
      return self.booked

    async def get_deduction_share_booked_by_payout(_session: AsyncSession, *args: Any) -> DeductionShareBooked:
      self.calls.add("get_deduction_share_booked_by_payout", *args)
      return self.share

    monkeypatch.setattr(issue_credit_note.public_v1, "check_period_lock", check_period_lock)
    monkeypatch.setattr(issue_credit_note, "book_invoice", book_invoice)
    monkeypatch.setattr(issue_credit_note, "get_deduction_share_booked_by_payout", get_deduction_share_booked_by_payout)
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

  async def issue(
    self,
    credit_note: dict[str, Any],
    original: dict[str, Any],
    accounting_method: str,
    *,
    entity_type: str = "enskild_firma",
    defer_invoice_booking: bool = False,
  ) -> issue_credit_note.IssueCreditNoteResult:
    return await issue_credit_note.issue_credit_note(
      self.session,
      company_id=self.company,
      user_id=self.user.id,
      credit_note=credit_note,
      original_invoice=original,
      entity_type=entity_type,
      accounting_method=accounting_method,
      defer_invoice_booking=defer_invoice_booking,
    )


@pytest.fixture
def credit_world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> CreditWorld:
  return CreditWorld(session, company, user, monkeypatch)


@pytest.mark.asyncio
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
    assert posting()["link_basis"]["link_basis"] == "user_created"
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

  async def test_leaves_nothing_to_pay_on_the_credited_original_in_the_write_that_moves_it_to_credited(
    self, session: AsyncSession, company: UUID, credit_world: CreditWorld
  ) -> None:
    # crm#1886: the original kept the amount it asked for before the credit, so a reader of remaining_amount alone was told
    # the customer still owed it.
    credit_note, original = await credit_world.seed()
    await credit_world.issue(credit_note, original, "cash")
    row = await whole_invoice(session, original["id"])
    assert (row["status"], row["remaining_amount"]) == ("credited", 0)
    # Compare-and-set on the statuses a credit may leave: anything else is not moved, and keeps what it owes.
    draft = await insert_invoice(session, company, credit_world.user.id, status="draft", remaining_amount=Decimal(12500))
    assert await mark_original_invoice_credited(session, company, str(draft)) == (False, None)
    row = await whole_invoice(session, draft)
    assert (row["status"], row["remaining_amount"]) == ("draft", 12500)

  async def test_does_not_touch_the_original_when_the_credit_could_not_be_booked(self, session: AsyncSession, credit_world: CreditWorld) -> None:
    credit_note, original = await credit_world.seed()
    before = await whole_invoice(session, original["id"])
    credit_world.journal = RuntimeError("Perioden är låst")
    result = await credit_world.issue(credit_note, original, "accrual")
    assert result.complete is False
    assert await whole_invoice(session, original["id"]) == before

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


@pytest.mark.asyncio
class TestIssueCreditNoteDeferredOriginal:
  """accounted#45: under faktureringsmetoden with defer_invoice_booking a sent invoice can still lack its verifikat. Its
  credit must not reverse a sale the books never recorded: the original is booked first (the Bokför step), then the credit
  posts."""

  async def seed(self, world: CreditWorld) -> tuple[dict[str, Any], dict[str, Any]]:
    credit_note, original = await world.seed()
    return credit_note, {**original, "journal_entry_id": None, "paid_at": None, "paid_amount": 0}

  async def books_original(self, world: CreditWorld, voucher_number: int = 7) -> str:
    entry = await posted(world.session, world.company, world.user, voucher_number=voucher_number)
    world.booked = Outcome(ok=True, data={"invoice": {}, "journal_entry_id": entry})
    return entry

  async def books_credit(self, world: CreditWorld) -> str:
    entry = await posted(world.session, world.company, world.user)
    world.journal = {"id": entry}
    return entry

  async def issue(self, world: CreditWorld, credit_note: dict[str, Any], original: dict[str, Any], **overrides: Any) -> issue_credit_note.IssueCreditNoteResult:
    options = {"accounting_method": "accrual", "defer_invoice_booking": True, **overrides}
    return await world.issue(credit_note, original, options.pop("accounting_method"), entity_type="aktiebolag", **options)

  async def test_books_the_original_first_through_the_bokfor_step_then_the_credit_that_refers_to_it(
    self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld
  ) -> None:
    credit_note, original = await self.seed(credit_world)
    original_je = await self.books_original(credit_world)
    credit_je = await self.books_credit(credit_world)
    result = await self.issue(credit_world, credit_note, original)
    assert result == issue_credit_note.IssueCreditNoteResult(
      complete=True,
      journal_entry_id=credit_je,
      journal_entry_required=True,
      repair_required=False,
      failures=[],
      original_journal_entry_id=original_je,
    )
    [(booking,)] = credit_world.calls.of("book_invoice")
    assert (booking["company_id"], booking["user_id"], booking["invoice_id"]) == (company, user.id, original["id"])
    # The credit is checked on its own date before the original is booked, and the original's verifikat comes before the
    # credit's, which names it.
    assert credit_world.calls.of("check_period_lock") == [(company, "2026-07-14")]
    assert credit_world.calls.order[:3] == ["check_period_lock", "book_invoice", "create_credit_note_journal_entry"]
    [(company_id, user_id, issued, entity_type, customer_name, voucher_ref, posting, options)] = credit_world.calls.of("create_credit_note_journal_entry")
    assert (company_id, user_id, issued["id"], issued["status"]) == (company, user.id, credit_note["id"], "sent")
    assert (entity_type, customer_name, voucher_ref, options) == ("aktiebolag", "Testkund", "A-7", {"deductionBookedSek": None})
    assert callable(posting)
    assert await invoice_status(session, credit_note["id"]) == ("sent", credit_je)
    assert (await invoice_status(session, original["id"]))[0] == "credited"

  async def test_refuses_the_credit_when_the_original_is_in_a_locked_period(self, session: AsyncSession, credit_world: CreditWorld) -> None:
    credit_note, original = await self.seed(credit_world)
    before = await whole_invoice(session, original["id"])
    credit_world.booked = Outcome(
      ok=False, code="PERIOD_LOCKED", details={"reason": "period_is_closed", "fiscal_period_id": "fp-old", "invoice_date": "2026-03-16"}
    )
    result = await self.issue(credit_world, credit_note, original)
    assert (result.complete, result.journal_entry_id, result.repair_required, result.original_journal_entry_id) == (False, None, False, None)
    [failure] = result.failures
    assert (failure.step, failure.code) == ("original_booking", "INVOICE_CREDIT_ORIGINAL_PERIOD_LOCKED")
    details = {"original_invoice_id": original["id"], "reason": "period_is_closed", "fiscal_period_id": "fp-old", "invoice_date": "2026-03-16"}
    assert failure.details == details
    # Nothing posts, the original stays as it was.
    assert credit_world.calls.of("create_credit_note_journal_entry") == []
    assert credit_world.calls.of("cancel_schedules_for_source") == []
    assert await whole_invoice(session, original["id"]) == before
    assert credit_issue_failure_code(result) == ("INVOICE_CREDIT_ORIGINAL_PERIOD_LOCKED", {**details, "failure_steps": ["original_booking"]})

  async def test_refuses_with_the_bokfor_steps_own_code_when_the_original_cannot_be_booked_for_another_reason(self, credit_world: CreditWorld) -> None:
    credit_note, original = await self.seed(credit_world)
    credit_world.booked = Outcome(ok=False, code="INVOICE_BOOK_NO_FISCAL_PERIOD", details={"invoiceDate": "2026-07-01"})
    result = await self.issue(credit_world, credit_note, original)
    [failure] = result.failures
    assert (failure.step, failure.code) == ("original_booking", "INVOICE_CREDIT_ORIGINAL_BOOK_FAILED")
    assert (failure.details or {})["original_booking_code"] == "INVOICE_BOOK_NO_FISCAL_PERIOD"
    assert credit_world.calls.of("create_credit_note_journal_entry") == []

  async def test_does_not_book_the_original_when_the_credits_own_date_cannot_take_its_verifikat(self, credit_world: CreditWorld) -> None:
    credit_note, original = await self.seed(credit_world)
    credit_world.lock = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-1"}
    result = await self.issue(credit_world, credit_note, original)
    assert result.complete is False
    assert [failure.step for failure in result.failures] == ["journal_entry"]
    assert credit_world.calls.of("book_invoice") == []
    assert credit_world.calls.of("create_credit_note_journal_entry") == []
    assert credit_issue_failure_code(result)[0] == "INVOICE_CREDIT_ISSUE_INCOMPLETE"

  async def test_keeps_the_booked_original_and_says_so_when_the_credit_itself_then_fails(self, credit_world: CreditWorld) -> None:
    credit_note, original = await self.seed(credit_world)
    original_je = await self.books_original(credit_world)
    credit_world.journal = RuntimeError("Perioden är låst")
    result = await self.issue(credit_world, credit_note, original)
    assert (result.complete, result.journal_entry_id, result.original_journal_entry_id) == (False, None, original_je)
    assert result.failures == [CreditNoteIssueFailure(step="journal_entry", reason="Perioden är låst Originalfakturan har bokförts. Försök kreditera igen.")]

  async def test_reverses_the_verifikat_a_concurrent_bokfor_posted_instead_of_failing(
    self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld
  ) -> None:
    credit_note, original = await self.seed(credit_world)
    concurrent_je = await posted(session, company, user, voucher_number=9)
    await self.books_credit(credit_world)
    credit_world.booked = Outcome(ok=False, code="INVOICE_BOOK_ALREADY_BOOKED")

    async def concurrent_bokfor() -> None:
      await session.execute(text("UPDATE invoices SET journal_entry_id = CAST(:j AS uuid) WHERE id = :i"), {"j": concurrent_je, "i": original["id"]})

    credit_world.during_booking = concurrent_bokfor
    result = await self.issue(credit_world, credit_note, original)
    assert (result.complete, result.original_journal_entry_id) == (True, concurrent_je)
    assert credit_world.calls.of("create_credit_note_journal_entry")[0][5] == "A-9"

  async def test_repairs_an_issued_credit_without_booking_anything_again(
    self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld
  ) -> None:
    credit_note, original = await self.seed(credit_world)
    credit_je = await posted(session, company, user, source_type="credit_note", source_id=credit_note["id"])
    result = await self.issue(credit_world, credit_note, original)
    assert (result.complete, result.journal_entry_id) == (True, credit_je)
    assert credit_world.calls.of("book_invoice") == []
    assert credit_world.calls.of("create_credit_note_journal_entry") == []

  async def test_leaves_a_booked_original_on_the_plain_reversal_path(self, session: AsyncSession, company: UUID, user: User, credit_world: CreditWorld) -> None:
    credit_note, original = await self.seed(credit_world)
    original_je = await posted(session, company, user, voucher_number=42)
    await self.books_credit(credit_world)
    result = await self.issue(credit_world, credit_note, {**original, "journal_entry_id": original_je})
    assert (result.complete, result.original_journal_entry_id) == (True, None)
    assert credit_world.calls.of("book_invoice") == []
    assert credit_world.calls.of("create_credit_note_journal_entry")[0][5] == "A-42"

  async def test_books_nothing_first_for_a_company_that_books_at_issue(self, credit_world: CreditWorld) -> None:
    # An unlinked original there is in the ledger already.
    credit_note, original = await self.seed(credit_world)
    await self.books_credit(credit_world)
    result = await self.issue(credit_world, credit_note, original, defer_invoice_booking=False)
    assert result.complete is True
    assert credit_world.calls.of("book_invoice") == []
    assert len(credit_world.calls.of("create_credit_note_journal_entry")) == 1

  async def test_keeps_kontantmetoden_as_it_was_an_unpaid_original_is_credited_without_any_verifikat(self, credit_world: CreditWorld) -> None:
    credit_note, original = await self.seed(credit_world)
    result = await self.issue(credit_world, credit_note, original, accounting_method="cash")
    assert result == issue_credit_note.IssueCreditNoteResult(complete=True, journal_entry_id=None, journal_entry_required=False, repair_required=False)
    assert credit_world.calls.of("book_invoice") == []
    assert credit_world.calls.of("create_credit_note_journal_entry") == []


@pytest.mark.asyncio
class TestIssueCreditNoteKontantmetodRotRutOriginal:
  """Kontantmetodens two steps (ML 2023:200 7 kap. 16 §): an original whose payment booked only the customer's share is
  credited for that share and what its payout booked of Skatteverket's, nothing more."""

  async def issue(self, world: CreditWorld, accounting_method: str) -> tuple[issue_credit_note.IssueCreditNoteResult, dict[str, Any]]:
    credit_note, original = await world.seed(original_status="paid")
    credit_note["items"] = [
      {
        "id": "item-1",
        "sort_order": 0,
        "description": "Arbete",
        "quantity": -1,
        "unit": "st",
        "unit_price": 10000,
        "line_total": -10000,
        "vat_rate": 25,
        "vat_amount": -2500,
        "deduction_type": "rot",
        "deduction_amount": 3750,
      }
    ]
    world.journal = {"id": await posted(world.session, world.company, world.user)}
    result = await world.issue(credit_note, {**original, "journal_entry_id": None, "paid_amount": 8750}, accounting_method)
    return result, original

  async def test_credits_the_customer_share_alone_while_skatteverkets_share_is_unbooked(self, company: UUID, credit_world: CreditWorld) -> None:
    credit_world.share = DeductionShareBooked(booked_sek=Decimal(0))
    result, original = await self.issue(credit_world, "cash")
    assert result.complete is True
    assert credit_world.calls.of("get_deduction_share_booked_by_payout") == [(company, {"id": original["id"], "journal_entry_id": None}, "2026-07-14")]
    assert credit_world.calls.of("create_credit_note_journal_entry")[0][7] == {"deductionBookedSek": 0}

  @pytest.mark.parametrize("booked_sek", [Decimal(3000), None])
  async def test_credits_what_a_partial_payout_booked_of_the_share_and_all_of_it_once_paid_in_full(
    self, credit_world: CreditWorld, booked_sek: Decimal | None
  ) -> None:
    credit_world.share = DeductionShareBooked(booked_sek=booked_sek)
    await self.issue(credit_world, "cash")
    assert credit_world.calls.of("create_credit_note_journal_entry")[0][7] == {"deductionBookedSek": booked_sek}

  async def test_refuses_before_posting_when_a_partial_beslut_over_several_invoices_names_no_per_invoice_amounts(self, credit_world: CreditWorld) -> None:
    details = {"request_id": "req-1", "reason": "per_invoice_amounts_unknown"}
    credit_world.share = DeductionShareBooked(code="ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", details=details)
    result, _original = await self.issue(credit_world, "cash")
    assert (result.complete, result.journal_entry_id) == (False, None)
    assert [(failure.step, failure.code) for failure in result.failures] == [("journal_entry", "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN")]
    assert credit_world.calls.of("create_credit_note_journal_entry") == []

  async def test_faktureringsmetoden_never_asks(self, credit_world: CreditWorld) -> None:
    await self.issue(credit_world, "accrual")
    assert credit_world.calls.of("get_deduction_share_booked_by_payout") == []
    assert credit_world.calls.of("create_credit_note_journal_entry")[0][7] == {"deductionBookedSek": None}
