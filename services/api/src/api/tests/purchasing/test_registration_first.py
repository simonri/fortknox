"""Port of src/lib/supplier-invoices/__tests__/registration-first.test.ts (30): settling a supplier invoice the books do not
have yet books its registration first, through the Bokför step, and a refusal there refuses the settlement before
anything is written.

The settings and invoices are rows. book_supplier_invoice and check_period_lock are stood in for, as in the TS: their own
rules are pinned by their own suites. "Reads no invoice" is checked on the statements sent.
"""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.models.user import User
from api.public_v1 import service as public_v1
from api.supplier_invoices import book_service
from api.supplier_invoices.registration_first import (
  RequiredRegistration,
  book_registration_before_settlement,
  book_registrations_before_batch_settlement,
  plan_registration_before_settlement,
  plan_registration_before_settlement_by_id,
  plan_registrations_before_batch_settlement,
  registration_payable_sek,
  settlement_books_registration_first,
)
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.purchasing.si_fakes import insert_si
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

SI_1, SI_2, SI_3 = (str(UUID(int=n)) for n in (1, 2, 3))
DEFERRED = {"accounting_method": "accrual", "defer_invoice_booking": True}
UNBOOKED: dict[str, Any] = {"id": SI_1, "registration_journal_entry_id": None, "is_credit_note": False}
NOT_REQUIRED = {"ok": True, "required": False}


def line(account: str, debit: Any, credit: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "line_description": None}


ENTRY = {
  "entry_date": "2026-05-02",
  "description": "Leverantörsfaktura LF-001",
  "lines": [line("6110", 800.04, 0), line("2641", 200.01, 0), line("2440", 0, 1000.05)],
  "total_debit": 1000.05,
  "total_credit": 1000.05,
  "balanced": True,
  "note": "",
}
DRY_RUN_OK = OperationOutcome(ok=True, dry_run=True, preview={"supplier_invoice_id": SI_1, "journal_entry": ENTRY, "creates_accrual_schedules": True})


def required(invoice_id: str) -> RequiredRegistration:
  return {
    "ok": True,
    "required": True,
    "supplierInvoiceId": invoice_id,
    "entry": ENTRY,
    "payableSek": Decimal("1000.05"),
    "createsAccrualSchedules": False,
  }


def refused(code: str, **details: Any) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details or None)


def booked(entry_id: str, *warnings: dict[str, str]) -> OperationOutcome:
  return OperationOutcome(ok=True, data={"supplier_invoice": {}, "journal_entry_id": entry_id}, warnings=list(warnings))


class Doors:
  """The Bokför step and the period lock as the doors reach them: queued answers first, then the default."""

  def __init__(self, ctx: OperationContext, user: User) -> None:
    self.ctx, self.session, self.company, self.user = ctx, ctx.session, ctx.company_id, user
    self.book_answers: list[OperationOutcome | Exception] = []
    self.book_calls: list[tuple[OperationContext, str, bool]] = []
    self.lock_answer: dict[str, Any] = {"locked": False, "fiscal_period_id": "fp-1"}
    self.lock_calls: list[tuple[Any, str]] = []
    self.statements: list[str] = []

  async def settings(self, **columns: Any) -> None:
    await set_settings(self.session, self.company, **(columns or DEFERRED))
    self.statements.clear()

  async def invoice(self, invoice_id: str = SI_1, **columns: Any) -> None:
    await insert_si(self.session, self.company, self.user.id, id=invoice_id, **columns)
    self.statements.clear()

  async def entry(self) -> str:
    return str(await posted_entry(self.session, self.company, self.user))

  def invoice_reads(self) -> list[str]:
    return [s for s in self.statements if "FROM supplier_invoices" in s]


@pytest_asyncio.fixture
async def doors(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Doors]:
  d = Doors(OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger()), user)

  async def book(ctx: OperationContext, invoice_id: str, *, dry_run: bool = False) -> OperationOutcome:
    d.book_calls.append((ctx, invoice_id, dry_run))
    answer = d.book_answers.pop(0) if d.book_answers else DRY_RUN_OK
    if isinstance(answer, Exception):
      # A statement refused inside the step, not only an exception: the caller's transaction must survive it.
      await ctx.session.execute(text("SELECT 1/0"))
    assert isinstance(answer, OperationOutcome)
    return answer

  async def lock(session: AsyncSession, company_id: Any, day: str) -> dict[str, Any]:
    d.lock_calls.append((company_id, day))
    return d.lock_answer

  def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
    d.statements.append(statement)

  monkeypatch.setattr(book_service, "book_supplier_invoice", book)
  monkeypatch.setattr(public_v1, "check_period_lock", lock)
  connection = (await session.connection()).sync_connection
  event.listen(connection, "before_cursor_execute", record)
  yield d
  event.remove(connection, "before_cursor_execute", record)


class TestSettlementBooksRegistrationFirst:
  def test_is_true_only_for_an_unbooked_invoice_of_a_company_that_books_in_a_separate_step(self) -> None:
    assert settlement_books_registration_first(DEFERRED, UNBOOKED) is True
    assert settlement_books_registration_first(DEFERRED, {**UNBOOKED, "registration_journal_entry_id": "je-1"}) is False
    assert settlement_books_registration_first(DEFERRED, {**UNBOOKED, "is_credit_note": True}) is False
    assert settlement_books_registration_first(DEFERRED, None) is False

  def test_kontantmetoden_books_the_whole_invoice_at_payment_never_first(self) -> None:
    assert settlement_books_registration_first({"accounting_method": "cash", "defer_invoice_booking": True}, UNBOOKED) is False
    assert settlement_books_registration_first({"accounting_method": "cash"}, UNBOOKED) is False

  def test_a_company_that_books_at_registration_a_missing_link_can_be_an_sie_imported_registration_so_never(self) -> None:
    assert settlement_books_registration_first({"accounting_method": "accrual", "defer_invoice_booking": False}, UNBOOKED) is False
    assert settlement_books_registration_first(None, UNBOOKED) is False


class TestRegistrationPayableSek:
  def test_is_the_net_2440_credit_of_the_registration_per_line_rounding_included(self) -> None:
    assert registration_payable_sek(ENTRY) == Decimal("1000.05")
    # A leverantörskreditfaktura keyed in as an invoice books 2440 on the debit side.
    assert registration_payable_sek({"lines": [line("2440", 0, 500), line("2440", 20, 0), line("1930", 0, 99)]}) == Decimal(480)


@pytest.mark.asyncio
class TestPlanRegistrationBeforeSettlement:
  async def test_reads_nothing_for_an_invoice_that_is_booked_already_or_a_credit_note(self, doors: Doors) -> None:
    await doors.settings()
    for invoice in ({**UNBOOKED, "registration_journal_entry_id": "je-1"}, {**UNBOOKED, "is_credit_note": True}):
      assert await plan_registration_before_settlement(doors.ctx, invoice) == NOT_REQUIRED
    assert (doors.statements, doors.book_calls) == ([], [])

  async def test_kontantmetoden_and_book_at_registration_companies_need_nothing_booked_first(self, doors: Doors) -> None:
    for settings in ({"accounting_method": "cash", "defer_invoice_booking": True}, {"accounting_method": "accrual", "defer_invoice_booking": False}):
      await doors.settings(**settings)
      assert await plan_registration_before_settlement(doors.ctx, UNBOOKED, settlement_date="2026-05-12") == NOT_REQUIRED
    assert (doors.book_calls, doors.lock_calls) == ([], [])

  async def test_fails_closed_when_the_company_settings_cannot_be_read(self, doors: Doors) -> None:
    await doors.session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_gone"))
    failed = {"ok": False, "code": "SI_BOOK_FAILED", "details": {"registration_first": True, "supplier_invoice_id": SI_1}}
    assert await plan_registration_before_settlement(doors.ctx, UNBOOKED) == failed
    assert await plan_registration_before_settlement_by_id(doors.ctx, SI_1) == failed
    assert doors.book_calls == []

  async def test_runs_the_bokfor_dry_run_and_answers_its_verifikat_and_the_244x_sek_it_leaves(self, doors: Doors) -> None:
    await doors.settings()
    plan = await plan_registration_before_settlement(doors.ctx, UNBOOKED, settlement_date="2026-05-12")
    assert plan == {**required(SI_1), "createsAccrualSchedules": True}
    assert doors.lock_calls == [(doors.company, "2026-05-12")]
    assert doors.book_calls == [(doors.ctx, SI_1, True)]

  async def test_refuses_a_locked_payment_date_before_the_dry_run(self, doors: Doors) -> None:
    # Never a registration for a payment that cannot post.
    await doors.settings()
    doors.lock_answer = {"locked": True, "reason": "company_lock_date_covers", "fiscal_period_id": "fp-1"}
    assert await plan_registration_before_settlement(doors.ctx, UNBOOKED, settlement_date="2026-05-12") == {
      "ok": False,
      "code": "SI_PAID_PERIOD_LOCKED",
      "details": {
        "reason": "company_lock_date_covers",
        "fiscal_period_id": "fp-1",
        "payment_date": "2026-05-12",
        "registration_first": True,
        "supplier_invoice_id": SI_1,
      },
    }
    assert doors.book_calls == []

  async def test_refuses_a_payment_date_no_fiscal_year_covers(self, doors: Doors) -> None:
    await doors.settings()
    doors.lock_answer = {"locked": False, "reason": "no_fiscal_period"}
    assert await plan_registration_before_settlement(doors.ctx, UNBOOKED, settlement_date="2027-01-02") == {
      "ok": False,
      "code": "INVOICE_PAID_NO_FISCAL_PERIOD",
      "details": {"payment_date": "2027-01-02", "registration_first": True, "supplier_invoice_id": SI_1},
    }

  async def test_without_a_settlement_date_only_the_bokfor_rules_apply(self, doors: Doors) -> None:
    # A link to an existing verifikat.
    await doors.settings()
    await plan_registration_before_settlement(doors.ctx, UNBOOKED)
    assert (doors.lock_calls, len(doors.book_calls)) == ([], 1)

  async def test_passes_the_bokfor_steps_refusal_through_with_its_code_and_details(self, doors: Doors) -> None:
    await doors.settings()
    doors.book_answers = [refused("PERIOD_LOCKED", reason="period_locked_at_set", invoice_date="2026-03-02")]
    assert await plan_registration_before_settlement(doors.ctx, UNBOOKED, settlement_date="2026-05-12") == {
      "ok": False,
      "code": "PERIOD_LOCKED",
      "details": {"reason": "period_locked_at_set", "invoice_date": "2026-03-02", "registration_first": True, "supplier_invoice_id": SI_1},
    }

  async def test_hands_the_registration_builders_typed_error_to_the_door_verbatim(self, doors: Doors) -> None:
    await doors.settings()
    error = ValueError("accrual month locked")
    doors.book_answers = [OperationOutcome(ok=False, code="SI_BOOK_FAILED", error=error)]
    plan = await plan_registration_before_settlement(doors.ctx, UNBOOKED)
    assert (plan["ok"], plan.get("code"), plan.get("error")) == (False, "SI_BOOK_FAILED", error)

  async def test_a_paid_or_partially_paid_invoice_without_a_registration_is_refused_not_cleared_again(self, doors: Doors) -> None:
    await doors.settings()
    doors.book_answers = [refused("SI_BOOK_INVALID_STATUS", currentStatus="partially_paid")]
    plan = await plan_registration_before_settlement(doors.ctx, UNBOOKED)
    assert (plan["ok"], plan.get("code")) == (False, "SI_BOOK_INVALID_STATUS")

  async def test_an_invoice_booked_since_the_door_read_it_needs_nothing_more(self, doors: Doors) -> None:
    await doors.settings()
    doors.book_answers = [refused("SI_BOOK_ALREADY_BOOKED")]
    assert await plan_registration_before_settlement(doors.ctx, UNBOOKED) == NOT_REQUIRED

  async def test_never_raises_an_unexpected_failure_is_si_book_failed(self, doors: Doors) -> None:
    await doors.settings()
    doors.book_answers = [Exception("boom")]
    plan = await plan_registration_before_settlement(doors.ctx, UNBOOKED)
    assert (plan["ok"], plan.get("code")) == (False, "SI_BOOK_FAILED")
    assert (await doors.session.execute(text("SELECT 1"))).scalar_one() == 1


@pytest.mark.asyncio
class TestPlanRegistrationBeforeSettlementById:
  async def test_reads_the_invoice_only_when_the_company_books_in_a_separate_step(self, doors: Doors) -> None:
    await doors.invoice()
    await doors.settings(accounting_method="accrual")
    assert await plan_registration_before_settlement_by_id(doors.ctx, SI_1) == NOT_REQUIRED
    assert len(doors.statements) > 0
    assert doors.invoice_reads() == []

  async def test_a_booked_invoice_or_a_missing_one_needs_nothing_booked_first(self, doors: Doors) -> None:
    await doors.settings()
    await doors.invoice(registration_journal_entry_id=await doors.entry())
    assert await plan_registration_before_settlement_by_id(doors.ctx, SI_1) == NOT_REQUIRED
    assert await plan_registration_before_settlement_by_id(doors.ctx, str(uuid4())) == NOT_REQUIRED
    assert doors.book_calls == []

  async def test_an_unbooked_invoice_is_planned_like_the_object_form(self, doors: Doors) -> None:
    await doors.settings()
    await doors.invoice()
    assert await plan_registration_before_settlement_by_id(doors.ctx, SI_1) == {**required(SI_1), "createsAccrualSchedules": True}


@pytest.mark.asyncio
class TestBookRegistrationBeforeSettlement:
  async def test_is_a_no_op_when_nothing_is_required(self, doors: Doors) -> None:
    outcome = await book_registration_before_settlement(doors.ctx, {"ok": True, "required": False})
    assert outcome == {"ok": True, "journalEntryId": None, "bookedHere": False, "warnings": []}
    assert doors.book_calls == []

  async def test_books_through_the_bokfor_step_for_real_and_carries_its_warnings(self, doors: Doors) -> None:
    warning = {"code": "ACCRUAL_SCHEDULE_FAILED", "message_sv": "x", "message_en": "x"}
    doors.book_answers = [booked("je-registration", warning)]
    outcome = await book_registration_before_settlement(doors.ctx, required(SI_1))
    assert outcome == {"ok": True, "journalEntryId": "je-registration", "bookedHere": True, "warnings": [warning]}
    assert doors.book_calls == [(doors.ctx, SI_1, False)]

  async def test_a_concurrent_bokfor_the_settlement_clears_that_verifikat(self, doors: Doors) -> None:
    entry = await doors.entry()
    await doors.invoice(registration_journal_entry_id=entry)
    doors.book_answers = [refused("SI_BOOK_ALREADY_BOOKED")]
    outcome = await book_registration_before_settlement(doors.ctx, required(SI_1))
    assert outcome == {"ok": True, "journalEntryId": entry, "bookedHere": False, "warnings": []}

  async def test_a_refusal_at_commit_is_the_bokfor_code_with_details_registration_first(self, doors: Doors) -> None:
    doors.book_answers = [refused("SI_BOOK_CONFLICT")]
    outcome = await book_registration_before_settlement(doors.ctx, required(SI_1))
    assert outcome == {"ok": False, "code": "SI_BOOK_CONFLICT", "details": {"registration_first": True, "supplier_invoice_id": SI_1}}

  async def test_never_raises(self, doors: Doors) -> None:
    doors.book_answers = [Exception("boom")]
    outcome = await book_registration_before_settlement(doors.ctx, required(SI_1))
    assert (outcome["ok"], outcome.get("code")) == (False, "SI_BOOK_FAILED")
    assert (await doors.session.execute(text("SELECT 1"))).scalar_one() == 1


@pytest.mark.asyncio
class TestPlanRegistrationsBeforeBatchSettlement:
  @pytest.fixture
  def asked(self) -> list[str]:
    return []

  @pytest.fixture
  def settlement_date(self, asked: list[str]) -> Any:
    async def day() -> str:
      asked.append("2026-05-12")
      return asked[-1]

    return day

  async def test_a_company_that_does_not_book_in_a_separate_step_reads_no_invoice_and_no_date(
    self, doors: Doors, settlement_date: Any, asked: list[str]
  ) -> None:
    await doors.settings(accounting_method="accrual")
    outcome = await plan_registrations_before_batch_settlement(doors.ctx, [SI_1, SI_2], settlement_date=settlement_date)
    assert outcome == {"ok": True, "plans": []}
    assert (doors.invoice_reads(), asked) == ([], [])

  async def test_plans_only_the_unbooked_invoices_in_the_caller_order_with_the_date_checked_once(self, doors: Doors, settlement_date: Any) -> None:
    await doors.settings()
    await doors.invoice(SI_2)
    await doors.invoice(SI_1, registration_journal_entry_id=await doors.entry())
    await doors.invoice(SI_3)
    outcome = await plan_registrations_before_batch_settlement(doors.ctx, [SI_1, SI_3, SI_2, SI_3], settlement_date=settlement_date)
    assert outcome["ok"] is True
    assert [plan["supplierInvoiceId"] for plan in outcome["plans"]] == [SI_3, SI_2]
    assert [call[1] for call in doors.book_calls] == [SI_3, SI_2]
    assert len(doors.lock_calls) == 1

  async def test_refuses_a_locked_batch_date_with_the_batch_code_before_any_dry_run(self, doors: Doors, settlement_date: Any) -> None:
    await doors.settings()
    await doors.invoice()
    doors.lock_answer = {"locked": True, "reason": "period_is_closed"}
    outcome = await plan_registrations_before_batch_settlement(doors.ctx, [SI_1], settlement_date=settlement_date)
    assert (outcome["ok"], outcome.get("code")) == (False, "BATCH_PERIOD_LOCKED")
    assert doors.book_calls == []

  async def test_the_first_bokfor_refusal_refuses_the_batch(self, doors: Doors, settlement_date: Any) -> None:
    await doors.settings()
    await doors.invoice(SI_1)
    await doors.invoice(SI_2)
    doors.book_answers = [DRY_RUN_OK, refused("SI_BOOK_NO_FISCAL_PERIOD")]
    outcome = await plan_registrations_before_batch_settlement(doors.ctx, [SI_1, SI_2], settlement_date=settlement_date)
    assert outcome == {"ok": False, "code": "SI_BOOK_NO_FISCAL_PERIOD", "details": {"registration_first": True, "supplier_invoice_id": SI_2}}


@pytest.mark.asyncio
class TestBookRegistrationsBeforeBatchSettlement:
  async def test_books_each_in_order_and_names_what_it_posted(self, doors: Doors) -> None:
    doors.book_answers = [booked("je-a"), booked("je-b")]
    posted = {SI_1: "je-a", SI_2: "je-b"}
    assert await book_registrations_before_batch_settlement(doors.ctx, [required(SI_1), required(SI_2)]) == {
      "ok": True,
      "journalEntryIds": posted,
      "postedJournalEntryIds": posted,
      "warnings": [],
    }

  async def test_stops_at_the_first_refusal_and_names_the_registrations_posted_before_it(self, doors: Doors) -> None:
    doors.book_answers = [booked("je-a"), refused("SI_BOOK_CONFLICT")]
    outcome = await book_registrations_before_batch_settlement(doors.ctx, [required(SI_1), required(SI_2), required(SI_3)])
    assert (outcome["ok"], outcome.get("code"), outcome["postedJournalEntryIds"]) == (False, "SI_BOOK_CONFLICT", {SI_1: "je-a"})
    assert len(doors.book_calls) == 2
