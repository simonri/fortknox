"""Port of src/lib/supplier-invoices/__tests__/credit.test.ts (32): credit_supplier_invoice, the one credit service
behind the dashboard, v1 and MCP doors (issue #2980). The plain credit, the credit of an inbox credit note (date,
number and document from the document; partial and mismatching credit notes refused) and the guards that keep a
credit from landing half-way.

The TS queued Supabase answers and asserted the calls; here the original, its item, the settings, the fiscal year, the
inbox item and the document are rows, and the cases assert the rows afterwards. The TS mocked
createSupplierCreditNoteEntry, cancelSchedulesForSource, reverseEntry, bookSupplierInvoice and the Stockholm date; `seams`
replaces the same functions (the credit verifikat is a real posted entry, so the links hold) and records their calls.
The rows are held to the payable by the real rule, as in production.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import accruals_service, engine
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.accruals_service import CancelSchedulesResult
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.structured_errors import get_error_entry
from api.common.zod import safe_parse
from api.models.user import User
from api.supplier_invoices import book_service
from api.supplier_invoices import credit as credit_module
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.credit import CreditSupplierInvoiceInputSchema, credit_supplier_invoice
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_document
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.si_fakes import insert_payment_order, insert_si, insert_supplier, put, rows
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
ITEM_ID = "22222222-2222-4222-8222-222222222222"
SUPPLIER_ID = "55555555-5555-4555-8555-555555555555"
TODAY = "2026-09-27"

FULL_CREDIT_NOTE = {
  "documentKind": "credit_note",
  "supplier": {"name": "Programvara AB"},
  "invoice": {"invoiceNumber": "K-778", "invoiceDate": "2026-09-18", "currency": "SEK", "creditedInvoiceNumber": "10234"},
  "totals": {"subtotal": -8000, "vatAmount": -2000, "total": -10000},
  "lineItems": [],
}


@dataclass
class Seams:
  session: AsyncSession
  company: UUID
  user: User
  # createSupplierCreditNoteEntry's answer: "real" (a posted verifikat) or None (no fiscal year takes the date).
  entry_answer: Any = "real"
  # Credit the original from elsewhere while the verifikat posts (a concurrent credit winning the race).
  concurrent_credit: bool = False
  entry_calls: list[tuple[Any, ...]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)
  cancel_calls: list[dict[str, Any]] = field(default_factory=list)
  reverse_calls: list[tuple[Any, ...]] = field(default_factory=list)
  arrival_calls: int = 0
  events: list[Any] = field(default_factory=list)
  # bookSupplierInvoice's answers: the Bokför step's dry run, and its commit ("real": the original gets a verifikat).
  plan_answer: OperationOutcome = field(
    default_factory=lambda: OperationOutcome(ok=True, dry_run=True, preview={"journal_entry": {"entry_date": "2026-09-01", "lines": []}})
  )
  book_answer: Any = "real"
  book_calls: list[tuple[str, bool]] = field(default_factory=list)
  order: list[str] = field(default_factory=list)
  original_entry_id: str | None = None

  def bokfor_commits(self) -> list[str]:
    return [invoice_id for invoice_id, dry_run in self.book_calls if not dry_run]

  async def emit(self, evt: Any) -> None:
    self.events.append(evt)


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Seams:
  s = Seams(session, company, user)
  real_arrival = purchasing.get_next_arrival_number

  async def credit_entry(*args: Any) -> Any:
    s.entry_calls.append(args)
    s.order.append("credit")
    if isinstance(s.entry_answer, BaseException):
      raise s.entry_answer
    if s.concurrent_credit:
      await session.execute(text("UPDATE supplier_invoices SET status = 'credited' WHERE id = :id"), {"id": ORIGINAL_ID})
    if s.entry_answer is None:
      return None
    entry_id = str(await posted_entry(session, company, user))
    s.entry_ids.append(entry_id)
    return {"id": entry_id}

  async def cancel(*args: Any, **kwargs: Any) -> CancelSchedulesResult:
    s.cancel_calls.append({"args": args, **kwargs})
    return CancelSchedulesResult(cancelled_schedules=1, reversed_entries=1, failed_reversals=0)

  async def reverse(*args: Any, **kwargs: Any) -> Any:
    s.reverse_calls.append(args)
    return {"id": "je-storno"}

  async def book(_ctx: Any, invoice_id: str, *, dry_run: bool = False) -> OperationOutcome:
    s.book_calls.append((invoice_id, dry_run))
    if dry_run:
      return s.plan_answer
    if isinstance(s.book_answer, OperationOutcome):
      return s.book_answer
    s.order.append("bokfor")
    s.original_entry_id = str(await posted_entry(session, company, user))
    return OperationOutcome(ok=True, data={"supplier_invoice": {"id": invoice_id}, "journal_entry_id": s.original_entry_id})

  async def arrival(*args: Any, **kwargs: Any) -> Any:
    s.arrival_calls += 1
    return await real_arrival(*args, **kwargs)

  monkeypatch.setattr(entries, "create_supplier_credit_note_entry", credit_entry)
  monkeypatch.setattr(accruals_service, "cancel_schedules_for_source", cancel)
  monkeypatch.setattr(engine, "reverse_entry", reverse)
  monkeypatch.setattr(book_service, "book_supplier_invoice", book)
  monkeypatch.setattr(credit_module, "today_iso_stockholm", lambda: TODAY)
  monkeypatch.setattr(purchasing, "get_next_arrival_number", arrival)
  return s


@pytest_asyncio.fixture
async def period(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))


async def happy(session: AsyncSession, company: UUID, user: User, *, items: int = 1, item: dict[str, Any] | None = None, **overrides: Any) -> str:
  """happyTables: faktureringsmetoden, no lock date, the original (8 000 + 2 000 moms) from Programvara AB with its
  periodised percent-shaped item, `items` times over."""
  await set_settings(session, company, accounting_method="accrual", bookkeeping_locked_through=None)
  await insert_supplier(session, company, user.id, supplier_id=SUPPLIER_ID, name="Programvara AB")
  values: dict[str, Any] = {
    "id": ORIGINAL_ID,
    "supplier_id": SUPPLIER_ID,
    "supplier_invoice_number": "10234",
    "invoice_date": date(2026, 9, 1),
    "due_date": date(2026, 10, 1),
    "status": "approved",
    "subtotal": 8000,
    "vat_amount": 2000,
    "total": 10000,
    "remaining_amount": 10000,
    **overrides,
  }
  await insert_si(session, company, user.id, **values)
  # The legacy percent-shaped rate (vat_rate 25), from before supplier_invoice_items_vat_rate_fraction (NOT VALID, so
  # old rows keep it): the constraint is lifted for this insert only.
  await session.execute(text("ALTER TABLE supplier_invoice_items DROP CONSTRAINT supplier_invoice_items_vat_rate_fraction"))
  for sort_order in range(items):
    await put(
      session,
      "supplier_invoice_items",
      {
        "supplier_invoice_id": ORIGINAL_ID,
        "sort_order": sort_order,
        "description": "Licens",
        "quantity": 1,
        "unit": "st",
        "unit_price": 8000,
        "line_total": 8000,
        "account_number": "5420",
        "vat_rate": 25,
        "vat_amount": 2000,
        "reverse_charge_rate": None,
        "apply_slp": False,
        "dimensions": {},
        "accrual_period_start": date(2026, 9, 1),
        "accrual_period_end": date(2026, 12, 31),
        "accrual_balance_account": "1790",
        **(item or {}),
      },
    )
  await session.execute(
    text("ALTER TABLE supplier_invoice_items ADD CONSTRAINT supplier_invoice_items_vat_rate_fraction CHECK (vat_rate >= 0 AND vat_rate <= 1) NOT VALID")
  )
  return ORIGINAL_ID


async def inbox_item(session: AsyncSession, company: UUID, user: User, extracted: dict[str, Any], *, document_id: UUID | None = None, **overrides: Any) -> str:
  item_id = str(uuid4())
  await put(
    session,
    "invoice_inbox_items",
    {
      "id": item_id,
      "user_id": user.id,
      "company_id": company,
      "status": "received",
      "source": "upload",
      "document_id": str(document_id) if document_id else None,
      "matched_supplier_id": SUPPLIER_ID,
      "extracted_data": extracted,
      **overrides,
    },
  )
  return item_id


def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


async def credit(seams: Seams, input_: dict[str, Any] | None = None, *, dry_run: bool = False) -> OperationOutcome:
  return await credit_supplier_invoice(ctx(seams.session, seams.company, seams.user), ORIGINAL_ID, input_ or {}, dry_run=dry_run, emit=seams.emit)


async def credit_notes(session: AsyncSession) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM supplier_invoices WHERE credited_invoice_id = :id", id=ORIGINAL_ID)


async def original_row(session: AsyncSession) -> dict[str, Any]:
  [row] = await rows(session, "SELECT status, remaining_amount FROM supplier_invoices WHERE id = :id", id=ORIGINAL_ID)
  return row


async def expect_nothing_written(seams: Seams) -> None:
  """No ankomstnummer drawn, no row written, nothing posted."""
  assert seams.arrival_calls == 0
  assert await credit_notes(seams.session) == []
  assert await original_row(seams.session) == {"status": "approved", "remaining_amount": 10000}
  assert seams.entry_calls == []
  assert seams.reverse_calls == []


@pytest.mark.usefixtures("period")
class TestPlainKreditera:
  async def test_mirrors_the_whole_original_dated_today_numbered_kredit_and_flips_the_original(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)

    outcome = await credit(seams)

    assert outcome.ok is True
    [row] = await credit_notes(session)
    assert row["supplier_invoice_number"] == "KREDIT-10234"
    assert str(row["invoice_date"]) == TODAY
    assert row["status"] == "credited"
    assert row["is_credit_note"] is True
    assert str(row["credited_invoice_id"]) == ORIGINAL_ID
    assert row["total"] == 10000
    assert row["document_id"] is None
    # The reversal is computed from the ORIGINAL items (17xx interim account).
    [item] = seams.entry_calls[0][4]
    assert (item["vat_rate"], item["accrual_balance_account"], item["accrual_period_end"]) == (25, "1790", "2026-12-31")
    # ...and checked against what the original owes on 2440.
    assert seams.entry_calls[0][7] == 10000
    assert await original_row(session) == {"status": "credited", "remaining_amount": 0}
    # Periodisering stops on the credit date.
    [cancel] = seams.cancel_calls
    assert cancel["args"][1:] == (str(company), user.id)
    assert (cancel["supplier_invoice_id"], cancel["reversal_date"]) == (ORIGINAL_ID, TODAY)
    assert [evt.type for evt in seams.events] == ["supplier_invoice.credited"]

  async def test_copies_the_reverse_charge_rate_the_slp_flag_and_the_dimensions_onto_the_credit_items(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    await credit(seams)
    [row] = await credit_notes(session)
    [item] = await rows(
      session, "SELECT vat_rate, reverse_charge_rate, apply_slp, dimensions FROM supplier_invoice_items WHERE supplier_invoice_id = :id", id=row["id"]
    )
    assert item == {"vat_rate": 0.25, "reverse_charge_rate": None, "apply_slp": False, "dimensions": {}}

  async def test_answers_si_not_found_for_an_invoice_outside_the_company(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    await insert_si(session, other, user.id, id=ORIGINAL_ID)
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_NOT_FOUND")

  async def test_refuses_an_already_credited_invoice_and_a_credit_note(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    await happy(session, company, user, status="credited")
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_ALREADY_CREDITED")
    # A credit note row rests at 'credited' with nothing to pay (supplier_invoices_credit_note_not_payable); the credit
    # note check comes first, so it answers VALIDATION_ERROR, not "already credited".
    await session.execute(text("UPDATE supplier_invoices SET is_credit_note = true, remaining_amount = 0 WHERE id = :id"), {"id": ORIGINAL_ID})
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "VALIDATION_ERROR")

  async def test_refuses_while_a_signed_bank_payment_will_still_execute(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    # Crediting would leave the bank paying a closed invoice.
    await happy(session, company, user)
    order_id = await insert_payment_order(
      session, company, user, ORIGINAL_ID, status="accepted", provider="open_payments", requested_execution_date=date(2026, 10, 30)
    )
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_BANK_PAYMENT_UNDER_WAY")
    assert (str(outcome.details["payment_order_id"]), outcome.details["payment_order_status"]) == (order_id, "accepted")
    await expect_nothing_written(seams)

  async def test_refuses_a_locked_period_before_anything_is_written(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    await happy(session, company, user)
    await set_settings(session, company, bookkeeping_locked_through=date(2026, 12, 31))
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_PERIOD_LOCKED")
    assert await credit_notes(session) == []
    assert seams.arrival_calls == 0

  async def test_rolls_the_credit_note_back_when_no_fiscal_year_takes_the_verifikat(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    seams.entry_answer = None
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_FAILED")
    assert await credit_notes(session) == []
    assert await original_row(session) == {"status": "approved", "remaining_amount": 10000}

  async def test_takes_its_own_verifikat_back_when_a_concurrent_credit_won_the_race(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    seams.concurrent_credit = True
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_ALREADY_CREDITED")
    assert [call[1:] for call in seams.reverse_calls] == [(str(company), user.id, seams.entry_ids[0], TODAY)]
    assert seams.cancel_calls == []

  async def test_writes_nothing_on_a_dry_run_and_says_whether_a_verifikat_would_post(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    outcome = await credit(seams, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview is not None
    assert (outcome.preview["credit_date"], outcome.preview["date_source"], outcome.preview["would_create_reversal_journal_entry"]) == (TODAY, "today", True)
    assert seams.arrival_calls == 0
    assert await credit_notes(session) == []
    assert await original_row(session) == {"status": "approved", "remaining_amount": 10000}
    assert seams.entry_calls == []

  async def test_compares_a_foreign_invoice_without_total_sek_at_its_own_rate(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    amounts = {"subtotal": 800, "vat_amount": 200, "total": 1000, "remaining_amount": 1000}
    await happy(
      session,
      company,
      user,
      item={"unit_price": 800, "line_total": 800, "vat_amount": 200},
      currency="EUR",
      exchange_rate=11.5,
      total_sek=None,
      **amounts,
    )
    outcome = await credit(seams)
    assert outcome.ok is True, outcome
    assert seams.entry_calls[0][7] == 11500


@pytest.mark.usefixtures("period")
class TestRowsThatDoNotAddUpToTheInvoice:
  """crm#1094: the rows carry twice what the invoice owes, or there are none, as a migration leaves some headers."""

  @pytest.mark.parametrize(
    ("items", "rows_payable_sek", "is_dry_run"),
    [
      # The TS's third commit case, rows never read (null), is the same empty list here: the rows come with the invoice.
      pytest.param(2, 20000, False, id="rows that miss the payable"),
      pytest.param(0, 0, False, id="an invoice with no rows at all"),
      pytest.param(2, 20000, True, id="rows that miss the payable, on a dry run"),
      pytest.param(0, 0, True, id="an invoice with no rows at all, on a dry run"),
    ],
  )
  async def test_refuses_before_an_ankomstnummer_is_drawn_or_a_row_is_written(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams, items: int, rows_payable_sek: int, is_dry_run: bool
  ) -> None:
    await happy(session, company, user, items=items)
    outcome = await credit(seams, dry_run=is_dry_run)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_ROWS_MISMATCH")
    assert outcome.details == {"rows_payable_sek": rows_payable_sek, "invoice_payable_sek": 10000}
    entry = get_error_entry("SI_CREDIT_ROWS_MISMATCH")
    assert entry is not None and entry.http_status == 409 and "Ingenting har bokförts" in entry.message_sv
    await expect_nothing_written(seams)
    assert seams.events == []

  async def test_credits_an_unpaid_invoice_without_rows_under_kontantmetoden(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    # No verifikat is built from them.
    await happy(session, company, user, items=0)
    await set_settings(session, company, accounting_method="cash")
    outcome = await credit(seams)
    assert outcome.ok is True
    assert seams.entry_calls == []

  async def test_stops_before_the_ankomstnummer_when_the_lines_cannot_be_built_at_all(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # A foreign invoice without a rate.
    await happy(session, company, user, currency="EUR", exchange_rate=None, total_sek=115000)
    outcome = await credit(seams)
    assert outcome.ok is False
    assert isinstance(outcome.error, entries.SupplierInvoiceFxRateMissingError)
    await expect_nothing_written(seams)

  async def test_keeps_the_builder_as_the_backstop(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    # The rows fit when they are checked and no longer when the verifikat is built (changed in between): the builder's
    # refusal deletes the credit note row, never keeps it as reversed, and posts nothing.
    await happy(session, company, user)
    seams.entry_answer = entries.SupplierCreditNoteRowsMismatchError(-500, 125)
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_ROWS_MISMATCH")
    assert outcome.details == {"rows_payable_sek": -500, "invoice_payable_sek": 125}
    assert await credit_notes(session) == []
    assert await original_row(session) == {"status": "approved", "remaining_amount": 10000}
    assert seams.reverse_calls == []


@pytest.mark.usefixtures("period")
class TestCreditNoteFromTheInbox:
  async def test_books_on_the_credit_notes_date_with_its_number_and_document_and_marks_the_item_handled(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    document_id = await insert_document(session, company, user.id)
    item_id = await inbox_item(session, company, user, FULL_CREDIT_NOTE, document_id=document_id)

    outcome = await credit(seams, {"inbox_item_id": item_id})

    assert outcome.ok is True
    [row] = await credit_notes(session)
    assert (row["supplier_invoice_number"], str(row["invoice_date"]), str(row["document_id"])) == ("K-778", "2026-09-18", str(document_id))
    # The document becomes the credit verifikat's underlag.
    [doc] = await rows(session, "SELECT journal_entry_id, link_basis, link_evidence FROM document_attachments WHERE id = :id", id=document_id)
    assert (str(doc["journal_entry_id"]), doc["link_basis"], doc["link_evidence"]) == (seams.entry_ids[0], "user_created", None)
    [item] = await rows(session, "SELECT created_supplier_invoice_id FROM invoice_inbox_items WHERE id = CAST(:id AS uuid)", id=item_id)
    assert item["created_supplier_invoice_id"] == row["id"]
    assert (seams.cancel_calls[0]["supplier_invoice_id"], seams.cancel_calls[0]["reversal_date"]) == (ORIGINAL_ID, "2026-09-18")
    assert outcome.data is not None
    assert (outcome.data["journal_entry_id"], outcome.data["document_id"], str(outcome.data["inbox_item_id"])) == (
      seams.entry_ids[0],
      str(document_id),
      item_id,
    )

  async def test_lets_explicit_inputs_win_over_the_reading(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    await happy(session, company, user)
    item_id = await inbox_item(session, company, user, FULL_CREDIT_NOTE, document_id=await insert_document(session, company, user.id))
    await credit(seams, {"inbox_item_id": item_id, "credit_date": "2026-09-20", "supplier_credit_note_number": "KN-1"})
    [row] = await credit_notes(session)
    assert (row["supplier_invoice_number"], str(row["invoice_date"])) == ("KN-1", "2026-09-20")

  async def test_refuses_a_partial_credit_note_instead_of_crediting_the_whole_invoice(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    item_id = await inbox_item(session, company, user, {**FULL_CREDIT_NOTE, "totals": {"subtotal": -2000, "vatAmount": -500, "total": -2500}})
    outcome = await credit(seams, {"inbox_item_id": item_id})
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_PARTIAL")
    assert outcome.details is not None
    assert (outcome.details["credit_total"], outcome.details["invoice_total"]) == (2500, 10000)
    assert await credit_notes(session) == []
    assert await original_row(session) == {"status": "approved", "remaining_amount": 10000}

  async def test_refuses_a_credit_note_whose_amount_is_missing_larger_in_another_currency_or_from_another_supplier(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    other_supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()), name="Annan AB")
    for reading, overrides, reason in [
      ({**FULL_CREDIT_NOTE, "totals": {"subtotal": None, "vatAmount": None, "total": None}}, {}, "amount_missing"),
      ({**FULL_CREDIT_NOTE, "totals": {"subtotal": -9000, "vatAmount": -2250, "total": -11250}}, {}, "exceeds"),
      ({**FULL_CREDIT_NOTE, "invoice": {**FULL_CREDIT_NOTE["invoice"], "currency": "EUR"}}, {}, "currency"),
      (FULL_CREDIT_NOTE, {"matched_supplier_id": other_supplier}, "supplier"),
    ]:
      item_id = await inbox_item(session, company, user, reading, **overrides)
      outcome = await credit(seams, {"inbox_item_id": item_id})
      assert (outcome.ok, outcome.code, (outcome.details or {}).get("reason")) == (False, "SI_CREDIT_DOCUMENT_MISMATCH", reason), reason
    assert await credit_notes(session) == []

  async def test_refuses_an_item_that_is_already_handled_and_a_credit_note_dated_before_its_invoice(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await happy(session, company, user)
    handled_by = await insert_si(session, company, user.id, supplier_invoice_number="SI-X")
    item_id = await inbox_item(session, company, user, FULL_CREDIT_NOTE, created_supplier_invoice_id=handled_by)
    outcome = await credit(seams, {"inbox_item_id": item_id})
    assert (outcome.ok, outcome.code) == (False, "INBOX_ITEM_ALREADY_CONVERTED")

    early = await inbox_item(session, company, user, {**FULL_CREDIT_NOTE, "invoice": {**FULL_CREDIT_NOTE["invoice"], "invoiceDate": "2026-08-15"}})
    outcome = await credit(seams, {"inbox_item_id": early})
    assert (outcome.ok, outcome.code, (outcome.details or {}).get("field")) == (False, "VALIDATION_ERROR", "credit_date")

  async def test_refuses_a_document_that_already_belongs_to_another_verifikat(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    await happy(session, company, user)
    document_id = await insert_document(session, company, user.id, journal_entry_id=await posted_entry(session, company, user))
    item_id = await inbox_item(session, company, user, FULL_CREDIT_NOTE, document_id=document_id)
    outcome = await credit(seams, {"inbox_item_id": item_id})
    assert (outcome.ok, outcome.code, (outcome.details or {}).get("reason")) == (False, "SI_CREDIT_DOCUMENT_UNAVAILABLE", "linked")

  async def test_refuses_the_credit_notes_own_date_when_its_period_is_locked_never_re_dating_it(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams, period: UUID
  ) -> None:
    await happy(session, company, user)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-09-25T00:00:00Z' WHERE id = :id"), {"id": period})
    item_id = await inbox_item(session, company, user, FULL_CREDIT_NOTE, document_id=await insert_document(session, company, user.id))
    outcome = await credit(seams, {"inbox_item_id": item_id})
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_PERIOD_LOCKED")
    assert outcome.details is not None
    assert (outcome.details["credit_date"], outcome.details["date_source"]) == ("2026-09-18", "document")


class TestCreditSupplierInvoiceInputSchema:
  async def test_accepts_an_empty_body_and_refuses_unknown_or_malformed_fields(self) -> None:
    assert safe_parse(CreditSupplierInvoiceInputSchema, {}).success is True
    assert safe_parse(CreditSupplierInvoiceInputSchema, {"credit_date": "18/9 2026"}).success is False
    assert safe_parse(CreditSupplierInvoiceInputSchema, {"inbox_item_id": "nope"}).success is False
    assert safe_parse(CreditSupplierInvoiceInputSchema, {"amount": 100}).success is False


@pytest.mark.usefixtures("period")
class TestADeferredOriginalThatWasNeverBooked:
  """accounted#58: a deferring company's original is booked first, through the Bokför step."""

  async def deferred(self, session: AsyncSession, company: UUID, user: User, **overrides: Any) -> None:
    await happy(session, company, user, **overrides)
    await set_settings(session, company, defer_invoice_booking=True)

  async def test_books_the_registration_first_through_the_bokfor_step_then_posts_the_credit(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await self.deferred(session, company, user)
    outcome = await credit(seams)
    assert outcome.ok is True and outcome.data is not None
    assert (outcome.data["journal_entry_id"], outcome.data["original_journal_entry_id"]) == (seams.entry_ids[0], seams.original_entry_id)
    assert seams.order == ["bokfor", "credit"]
    assert seams.bokfor_commits() == [ORIGINAL_ID]
    # The credit still reverses the original's own rows.
    assert [(i["account_number"], i["accrual_balance_account"]) for i in seams.entry_calls[0][4]] == [("5420", "1790")]

  async def test_says_on_a_dry_run_that_the_original_books_first_with_its_verifikat_and_writes_nothing(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await self.deferred(session, company, user)
    outcome = await credit(seams, dry_run=True)
    assert outcome.ok and outcome.dry_run and outcome.preview is not None
    assert outcome.preview["would_create_reversal_journal_entry"] is True
    assert outcome.preview["would_book_original_first"] is True
    assert outcome.preview["original_journal_entry"]["entry_date"] == "2026-09-01"
    assert seams.bokfor_commits() == []
    await expect_nothing_written(seams)

  async def test_refuses_when_the_originals_date_is_locked_before_anything_is_written(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await self.deferred(session, company, user)
    locked = {"reason": "period_locked", "invoice_date": "2026-09-01"}
    seams.plan_answer = OperationOutcome(ok=False, code="PERIOD_LOCKED", details=locked)
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_CREDIT_ORIGINAL_PERIOD_LOCKED", {"original_id": ORIGINAL_ID, **locked})
    entry = get_error_entry("SI_CREDIT_ORIGINAL_PERIOD_LOCKED")
    assert entry is not None and entry.http_status == 400
    assert seams.bokfor_commits() == []
    await expect_nothing_written(seams)

  async def test_refuses_with_the_bokfor_code_on_any_other_refusal(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    await self.deferred(session, company, user)
    seams.plan_answer = OperationOutcome(ok=False, code="SI_BOOK_NO_FISCAL_PERIOD", details={"invoiceDate": "2026-09-01"})
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_ORIGINAL_BOOK_FAILED")
    assert (outcome.details["original_id"], outcome.details["original_booking_code"]) == (ORIGINAL_ID, "SI_BOOK_NO_FISCAL_PERIOD")
    entry = get_error_entry("SI_CREDIT_ORIGINAL_BOOK_FAILED")
    assert entry is not None and entry.http_status == 400
    await expect_nothing_written(seams)

  async def test_refuses_when_the_bokfor_step_itself_refuses_at_commit_before_the_credit_note_exists(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # A change since the dry run.
    await self.deferred(session, company, user)
    seams.book_answer = OperationOutcome(ok=False, code="SI_BOOK_CONFLICT")
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_ORIGINAL_BOOK_FAILED")
    assert outcome.details["original_booking_code"] == "SI_BOOK_CONFLICT"
    await expect_nothing_written(seams)

  async def test_names_the_booked_original_when_the_credit_fails_after_it(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    # failed_partial, never a silent half
    await self.deferred(session, company, user)
    seams.entry_answer = None
    outcome = await credit(seams)
    assert (outcome.ok, outcome.code) == (False, "SI_CREDIT_FAILED")
    assert outcome.details["original_journal_entry_id"] == seams.original_entry_id
    assert outcome.partial_posted_ids == {"original_journal_entry_id": seams.original_entry_id}

  async def test_credits_against_a_concurrent_bokfors_verifikat_without_booking_again(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await self.deferred(session, company, user)
    seams.plan_answer = OperationOutcome(ok=False, code="SI_BOOK_ALREADY_BOOKED")
    outcome = await credit(seams)
    assert outcome.ok is True and outcome.data is not None
    assert (outcome.data["journal_entry_id"], outcome.data["original_journal_entry_id"]) == (seams.entry_ids[0], None)
    assert seams.bokfor_commits() == []

  async def test_books_nothing_first_for_an_original_that_is_already_booked(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    await self.deferred(session, company, user, registration_journal_entry_id=await posted_entry(session, company, user))
    outcome = await credit(seams)
    assert outcome.ok is True and outcome.data is not None
    assert (outcome.data["journal_entry_id"], outcome.data["original_journal_entry_id"]) == (seams.entry_ids[0], None)
    assert seams.book_calls == []

  async def test_leaves_a_company_that_books_at_registration_as_before(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    # An unlinked original there is reversed directly.
    await happy(session, company, user)
    outcome = await credit(seams)
    assert outcome.ok is True and outcome.data is not None
    assert (outcome.data["journal_entry_id"], outcome.data["original_journal_entry_id"]) == (seams.entry_ids[0], None)
    assert seams.book_calls == []

  async def test_books_nothing_at_all_under_kontantmetoden_for_an_unpaid_original_defer_flag_or_not(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await self.deferred(session, company, user)
    await set_settings(session, company, accounting_method="cash")
    outcome = await credit(seams)
    assert outcome.ok is True and outcome.data is not None
    assert (outcome.data["journal_entry_id"], outcome.data["original_journal_entry_id"]) == (None, None)
    assert seams.book_calls == []
    assert seams.entry_calls == []
