"""Port of src/lib/supplier-invoices/__tests__/registration-first.test.ts, the cases of the one-invoice form (21 of 30; the
ById and batch forms are purchasing.api.10's): settling a supplier invoice the books do not have yet books its registration
first, through the Bokför step, and a refusal there refuses the settlement before anything is written.

book_supplier_invoice and the period-lock check are stubbed, as in the TS: their own rules are pinned by their own suites.
What is pinned here is the order and the gates around them. The company settings and the invoice are rows.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import DbResult
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub
from api.models.user import User
from api.public_v1 import service as public_v1
from api.supplier_invoices import book_service, registration_first
from api.supplier_invoices.registration_first import (
  book_registration_before_settlement,
  plan_registration_before_settlement,
  plan_registration_before_settlement_by_id,
  registration_payable_sek,
  settlement_books_registration_first,
)
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.purchasing.si_fakes import insert_si
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import CapturingLogger

DEFERRED: dict[str, Any] = {"accounting_method": "accrual", "defer_invoice_booking": True}
UNBOOKED: dict[str, Any] = {"id": "si-1", "registration_journal_entry_id": None, "is_credit_note": False}
ENTRY: dict[str, Any] = {
  "entry_date": "2026-05-02",
  "description": "Leverantörsfaktura LF-001",
  "lines": [
    {"account_number": "6110", "debit_amount": 800.04, "credit_amount": 0, "line_description": None},
    {"account_number": "2641", "debit_amount": 200.01, "credit_amount": 0, "line_description": None},
    {"account_number": "2440", "debit_amount": 0, "credit_amount": 1000.05, "line_description": None},
  ],
  "total_debit": 1000.05,
  "total_credit": 1000.05,
  "balanced": True,
  "note": "",
}
REFUSED = {"registration_first": True, "supplier_invoice_id": "si-1"}


@dataclass
class World:
  ctx: OperationContext
  book_answer: Any
  lock_answer: dict[str, Any] = field(default_factory=lambda: {"locked": False, "fiscal_period_id": "fp-1"})
  book_calls: list[tuple[str, bool]] = field(default_factory=list)
  lock_calls: list[str] = field(default_factory=list)

  async def settings(self, **values: Any) -> None:
    await set_settings(self.ctx.session, self.ctx.company_id, **values)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> World:
  dry_run = OperationOutcome(ok=True, dry_run=True, preview={"supplier_invoice_id": "si-1", "journal_entry": ENTRY, "creates_accrual_schedules": True})
  w = World(OperationContext(session=session, company_id=company, user_id=user.id, log=CapturingLogger()), dry_run)  # type: ignore[arg-type]

  async def book(ctx: OperationContext, supplier_invoice_id: str, *, dry_run: bool = False) -> Any:
    assert ctx is w.ctx
    w.book_calls.append((supplier_invoice_id, dry_run))
    if isinstance(w.book_answer, BaseException):
      raise w.book_answer
    return w.book_answer

  async def lock(_session: Any, company_id: Any, day: str) -> dict[str, Any]:
    assert company_id == company
    w.lock_calls.append(day)
    return w.lock_answer

  monkeypatch.setattr(book_service, "book_supplier_invoice", book)
  monkeypatch.setattr(public_v1, "check_period_lock", lock)
  return w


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


def test_registration_payable_sek_is_the_net_2440_credit_of_the_registration_per_line_rounding_included() -> None:
  assert float(registration_payable_sek(ENTRY)) == 1000.05
  # A leverantörskreditfaktura keyed in as an invoice books 2440 on the debit side.
  lines = [
    {"account_number": "2440", "debit_amount": 0, "credit_amount": 500},
    {"account_number": "2440", "debit_amount": 20, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 99},
  ]
  assert registration_payable_sek({"lines": lines}) == 480


@pytest.mark.asyncio
class TestPlanRegistrationBeforeSettlement:
  async def test_reads_nothing_for_an_invoice_that_is_booked_already_or_a_credit_note(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_read(*_args: Any) -> Any:
      raise AssertionError("no read needed")

    monkeypatch.setattr(registration_first, "attempt", no_read)
    for invoice in ({**UNBOOKED, "registration_journal_entry_id": "je-1"}, {**UNBOOKED, "is_credit_note": True}):
      assert await plan_registration_before_settlement(world.ctx, invoice) == {"ok": True, "required": False}
    assert world.book_calls == []

  async def test_kontantmetoden_and_book_at_registration_companies_need_nothing_booked_first(self, world: World) -> None:
    for settings in ({"accounting_method": "cash", "defer_invoice_booking": True}, {"accounting_method": "accrual", "defer_invoice_booking": False}):
      await world.settings(**settings)
      assert await plan_registration_before_settlement(world.ctx, UNBOOKED, {"settlementDate": "2026-05-12"}) == {"ok": True, "required": False}
    assert (world.book_calls, world.lock_calls) == ([], [])

  async def test_fails_closed_when_the_company_settings_cannot_be_read(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout(*_args: Any) -> DbResult:
      return DbResult(rows=[], error=RuntimeError("timeout"))  # type: ignore[arg-type]

    monkeypatch.setattr(registration_first, "attempt", timeout)
    monkeypatch.setattr(registration_first, "db_message", str)
    assert await plan_registration_before_settlement(world.ctx, UNBOOKED) == {"ok": False, "code": "SI_BOOK_FAILED", "details": REFUSED}
    assert world.book_calls == []

  async def test_runs_the_bokfor_dry_run_and_answers_its_verifikat_and_the_244x_sek_it_leaves(self, world: World) -> None:
    await world.settings(**DEFERRED)
    plan = await plan_registration_before_settlement(world.ctx, UNBOOKED, {"settlementDate": "2026-05-12"})
    assert float(plan.pop("payableSek")) == 1000.05
    assert plan == {"ok": True, "required": True, "supplierInvoiceId": "si-1", "entry": ENTRY, "createsAccrualSchedules": True}
    assert (world.lock_calls, world.book_calls) == (["2026-05-12"], [("si-1", True)])

  async def test_refuses_a_locked_payment_date_before_the_dry_run(self, world: World) -> None:
    await world.settings(**DEFERRED)
    world.lock_answer = {"locked": True, "reason": "company_lock_date_covers", "fiscal_period_id": "fp-1"}
    assert await plan_registration_before_settlement(world.ctx, UNBOOKED, {"settlementDate": "2026-05-12"}) == {
      "ok": False,
      "code": "SI_PAID_PERIOD_LOCKED",
      "details": {"reason": "company_lock_date_covers", "fiscal_period_id": "fp-1", "payment_date": "2026-05-12", **REFUSED},
    }
    assert world.book_calls == []

  async def test_refuses_a_payment_date_no_fiscal_year_covers(self, world: World) -> None:
    await world.settings(**DEFERRED)
    world.lock_answer = {"locked": False, "reason": "no_fiscal_period"}
    plan = await plan_registration_before_settlement(world.ctx, UNBOOKED, {"settlementDate": "2027-01-02"})
    assert (plan["ok"], plan["code"]) == (False, "INVOICE_PAID_NO_FISCAL_PERIOD")

  async def test_without_a_settlement_date_only_the_bokfor_rules_apply(self, world: World) -> None:
    await world.settings(**DEFERRED)
    await plan_registration_before_settlement(world.ctx, UNBOOKED)
    assert (world.lock_calls, world.book_calls) == ([], [("si-1", True)])

  async def test_passes_the_bokfor_steps_refusal_through_with_its_code_and_details(self, world: World) -> None:
    await world.settings(**DEFERRED)
    details = {"reason": "period_locked_at_set", "invoice_date": "2026-03-02"}
    world.book_answer = OperationOutcome(ok=False, code="PERIOD_LOCKED", details=details)
    assert await plan_registration_before_settlement(world.ctx, UNBOOKED, {"settlementDate": "2026-05-12"}) == {
      "ok": False,
      "code": "PERIOD_LOCKED",
      "details": {**details, **REFUSED},
    }

  async def test_hands_the_registration_builders_typed_error_to_the_door_verbatim(self, world: World) -> None:
    await world.settings(**DEFERRED)
    error = RuntimeError("accrual month locked")
    world.book_answer = OperationOutcome(ok=False, code="SI_BOOK_FAILED", error=error)
    plan = await plan_registration_before_settlement(world.ctx, UNBOOKED)
    assert (plan["ok"], plan["code"]) == (False, "SI_BOOK_FAILED")
    assert plan["error"] is error

  async def test_a_paid_or_partially_paid_invoice_without_a_registration_is_refused_not_cleared_again(self, world: World) -> None:
    await world.settings(**DEFERRED)
    world.book_answer = OperationOutcome(ok=False, code="SI_BOOK_INVALID_STATUS", details={"currentStatus": "partially_paid"})
    plan = await plan_registration_before_settlement(world.ctx, UNBOOKED)
    assert (plan["ok"], plan["code"]) == (False, "SI_BOOK_INVALID_STATUS")

  async def test_an_invoice_booked_since_the_door_read_it_needs_nothing_more(self, world: World) -> None:
    await world.settings(**DEFERRED)
    world.book_answer = OperationOutcome(ok=False, code="SI_BOOK_ALREADY_BOOKED")
    assert await plan_registration_before_settlement(world.ctx, UNBOOKED) == {"ok": True, "required": False}

  async def test_never_throws_an_unexpected_failure_is_si_book_failed_but_an_unported_step_stays_a_port_stub(self, world: World) -> None:
    await world.settings(**DEFERRED)
    world.book_answer = RuntimeError("boom")
    assert await plan_registration_before_settlement(world.ctx, UNBOOKED) == {"ok": False, "code": "SI_BOOK_FAILED", "details": REFUSED}
    world.book_answer = PortStub("x")
    with pytest.raises(PortStub):
      await plan_registration_before_settlement(world.ctx, UNBOOKED)


@pytest.mark.asyncio
class TestPlanRegistrationBeforeSettlementById:
  async def test_reads_the_invoice_only_when_the_company_books_in_a_separate_step(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.settings(accounting_method="accrual", defer_invoice_booking=False)
    reads: list[str] = []
    attempt = registration_first.attempt

    async def record(session: AsyncSession, sql: str, params: dict[str, Any]) -> DbResult:
      reads.append(sql)
      return await attempt(session, sql, params)

    monkeypatch.setattr(registration_first, "attempt", record)
    assert await plan_registration_before_settlement_by_id(world.ctx, str(uuid4())) == {"ok": True, "required": False}
    assert (len(reads), any("supplier_invoices" in sql for sql in reads)) == (1, False)

  async def test_a_booked_invoice_or_a_missing_one_needs_nothing_booked_first(self, world: World, session: AsyncSession, company: UUID, user: User) -> None:
    await world.settings(**DEFERRED)
    booked = await insert_si(session, company, user.id, registration_journal_entry_id=await posted_entry(session, company, user))
    for invoice_id in (booked, uuid4()):
      assert await plan_registration_before_settlement_by_id(world.ctx, str(invoice_id)) == {"ok": True, "required": False}
    assert world.book_calls == []

  async def test_an_unbooked_invoice_is_planned_like_the_object_form(self, world: World, session: AsyncSession, company: UUID, user: User) -> None:
    await world.settings(**DEFERRED)
    invoice_id = str(await insert_si(session, company, user.id))
    plan = await plan_registration_before_settlement_by_id(world.ctx, invoice_id, {"settlementDate": "2026-05-12"})
    assert (plan["ok"], plan["required"], float(plan["payableSek"])) == (True, True, 1000.05)
    assert (world.lock_calls, world.book_calls) == (["2026-05-12"], [(invoice_id, True)])


@pytest.mark.asyncio
class TestBookRegistrationBeforeSettlement:
  PLAN: dict[str, Any] = {"ok": True, "required": True, "supplierInvoiceId": "si-1", "entry": ENTRY, "payableSek": 1000.05, "createsAccrualSchedules": False}

  async def test_is_a_no_op_when_nothing_is_required(self, world: World) -> None:
    booked = await book_registration_before_settlement(world.ctx, {"ok": True, "required": False})
    assert booked == {"ok": True, "journalEntryId": None, "bookedHere": False, "warnings": []}
    assert world.book_calls == []

  async def test_books_through_the_bokfor_step_for_real_and_carries_its_warnings(self, world: World) -> None:
    warning = {"code": "ACCRUAL_SCHEDULE_FAILED", "message_sv": "x", "message_en": "x"}
    world.book_answer = OperationOutcome(ok=True, data={"supplier_invoice": {"id": "si-1"}, "journal_entry_id": "je-registration"}, warnings=[warning])
    booked = await book_registration_before_settlement(world.ctx, self.PLAN)
    assert booked == {"ok": True, "journalEntryId": "je-registration", "bookedHere": True, "warnings": [warning]}
    assert world.book_calls == [("si-1", False)]

  async def test_a_concurrent_bokfor_the_settlement_clears_that_verifikat(self, world: World, user: User) -> None:
    session, company = world.ctx.session, world.ctx.company_id
    other = await posted_entry(session, company, user)
    invoice_id = await insert_si(session, company, user.id, registration_journal_entry_id=other)
    world.book_answer = OperationOutcome(ok=False, code="SI_BOOK_ALREADY_BOOKED")
    booked = await book_registration_before_settlement(world.ctx, {**self.PLAN, "supplierInvoiceId": str(invoice_id)})
    assert booked == {"ok": True, "journalEntryId": str(other), "bookedHere": False, "warnings": []}

  async def test_a_refusal_at_commit_is_the_bokfor_code_with_details_registration_first(self, world: World) -> None:
    world.book_answer = OperationOutcome(ok=False, code="SI_BOOK_CONFLICT")
    assert await book_registration_before_settlement(world.ctx, self.PLAN) == {"ok": False, "code": "SI_BOOK_CONFLICT", "details": REFUSED}

  async def test_never_throws(self, world: World) -> None:
    world.book_answer = RuntimeError("boom")
    plan = {**self.PLAN, "supplierInvoiceId": str(uuid4())}
    assert (await book_registration_before_settlement(world.ctx, plan))["code"] == "SI_BOOK_FAILED"
