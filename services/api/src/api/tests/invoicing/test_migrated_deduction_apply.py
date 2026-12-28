"""Port of src/lib/invoices/__tests__/migrated-deduction-apply.test.ts (14 cases). The TS queued the RPC's answers and mocked
the engine; here the RPC, the engine and the rows are real, with the RPC wrapped to record its calls and to fail or refuse
where the case asks. The plans are what the planner hands on for this invoice (planMigratedDeduction is invoicing.api.25's)."""

from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import LedgerOperationContext
from api.bookkeeping.service import BookkeepingDatabaseError
from api.invoices import migrated_deduction_apply
from api.invoices.migrated_deduction_apply import (
  DeductionApplied,
  DeductionFailed,
  DeductionRefused,
  MigratedDeductionApplyOutcome,
  apply_migrated_deduction,
  ensure_deduction_accounts,
  repair_migrated_invoice_status,
)
from api.invoices.migrated_deduction_plan import ApplyPlan, StatusOnlyPlan
from api.invoices.migrated_deduction_rpc import MigratedDeductionResult, MigratedDeductionTrail
from api.parties.rpc import RpcError
from api.salary.personnummer import decrypt_personnummer
from api.settings import settings
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import as_user, scalar
from api.tests.invoicing.test_pg_migrated_invoice_deduction import EXPECTED, Case, seed_case
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-14"
BUYER_12 = "191212121212"
CORRELATION = str(uuid4())
TRAIL = MigratedDeductionTrail(provider="visma", consent_id=None, correlation_id=CORRELATION)
INDEX_MESSAGE = 'duplicate key value violates unique constraint "journal_entries_rot_rut_reclassification_live_unique"'


class Run:
  """A migrated invoice, and every call of the RPC with the number of vouchers that stood when it was made."""

  def __init__(self, case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    self.case, self.session, self.s, self.monkeypatch = case, case.session, case.s, monkeypatch
    self.calls: list[dict[str, Any]] = []
    # What the n-th call answers instead of the RPC.
    self.answers: dict[int, MigratedDeductionResult | Exception] = {}
    self.bookings = 0
    real_rpc = migrated_deduction_apply.apply_migrated_invoice_deduction
    real_book = migrated_deduction_apply.create_migrated_deduction_entry

    async def rpc(session: AsyncSession, company_id: Any, invoice_id: Any, **args: Any) -> MigratedDeductionResult:
      self.calls.append({"company_id": company_id, "invoice_id": invoice_id, **args, "vouchers": len(await self.vouchers())})
      answer = self.answers.get(len(self.calls))
      if isinstance(answer, Exception):
        raise answer
      return answer or await real_rpc(session, company_id, invoice_id, **args)

    async def book(*args: Any) -> Any:
      self.bookings += 1
      return await real_book(*args)

    monkeypatch.setattr(migrated_deduction_apply, "apply_migrated_invoice_deduction", rpc)
    monkeypatch.setattr(migrated_deduction_apply, "create_migrated_deduction_entry", book)

  def plan(self, **overrides: Any) -> ApplyPlan:
    base = ApplyPlan(
      invoice_id=str(self.case.invoice_id),
      deduction_type="rut",
      deduction_total=Decimal(3750),
      personnummer=BUYER_12,
      paid_on=None,
      resulting_status="sent",
      expected=EXPECTED,
      items=(self.case.row,),
    )
    return replace(base, **overrides)

  async def apply(self, plan: ApplyPlan | None = None, booking_date: str = TODAY) -> MigratedDeductionApplyOutcome:
    async with as_user(self.session, self.s.user_id, self.s.company_id):
      return await apply_migrated_deduction(
        self.session, self.s.company_id, self.s.user_id, plan or self.plan(), booking_date=booking_date, invoice_number="1042", trail=TRAIL
      )

  async def vouchers(self) -> list[UUID]:
    rows = await self.session.execute(
      text("SELECT id FROM journal_entries WHERE company_id = :c AND source_type = 'rot_rut_reclassification'"), {"c": self.s.company_id}
    )
    return list(rows.scalars())

  def refuse_booking(self, error: Exception) -> None:
    async def book(*_args: Any) -> Any:
      raise error

    self.monkeypatch.setattr(migrated_deduction_apply, "create_migrated_deduction_entry", book)


@pytest_asyncio.fixture
async def run(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Run:
  case = await seed_case(session)
  await insert_accounts(session, case.s.company_id, case.s.user_id, "1510", "1513")
  return Run(case, monkeypatch)


@pytest.mark.asyncio
class TestApplyMigratedDeduction:
  async def test_runs_the_dry_run_before_any_voucher_then_books_then_writes_with_the_voucher(self, run: Run) -> None:
    outcome = await run.apply()
    [voucher] = await run.vouchers()
    assert outcome == DeductionApplied(applied=True, status="sent", remaining_amount=Decimal(6250), journal_entry_id=str(voucher))
    check, write = run.calls
    assert (check["dry_run"], check["journal_entry_id"], check["vouchers"]) == (True, None, 0)
    assert (write["dry_run"], write["journal_entry_id"], write["vouchers"]) == (False, str(voucher), 1)
    for call in run.calls:
      assert (call["company_id"], call["invoice_id"]) == (run.s.company_id, str(run.case.invoice_id))
    assert (await run.case.invoice())["deduction_total"] == 3750

  async def test_books_debit_1513_credit_1510_for_the_deduction_dated_the_booking_day_sourced_to_the_invoice(self, run: Run) -> None:
    await run.apply()
    [voucher] = await run.vouchers()
    entry = (await run.session.execute(text("SELECT * FROM journal_entries WHERE id = :id"), {"id": voucher})).one()
    description = "RUT-avdrag faktura 1042, omföring vid systembyte"
    assert (str(entry.entry_date), entry.description, entry.source_id, entry.status) == (TODAY, description, run.case.invoice_id, "posted")
    assert entry.fiscal_period_id == run.s.fiscal_period_id
    lines = await run.session.execute(
      text("SELECT account_number, debit_amount, credit_amount, line_description FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
      {"id": voucher},
    )
    assert [tuple(line) for line in lines] == [("1513", 3750, 0, description), ("1510", 0, 3750, description)]

  async def test_the_vouchers_business_event_names_the_provider_the_deduction_came_from(self, run: Run) -> None:
    run.monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    await run.apply()
    [event] = (await run.session.execute(text("SELECT evidence FROM business_events WHERE company_id = :c"), {"c": run.s.company_id})).scalars()
    assert event == {"link_basis": "import_carried_over", "link_evidence": {"source_system": "visma"}}

  async def test_a_dry_run_refusal_books_nothing_and_returns_the_code(self, run: Run) -> None:
    drifted = run.plan(expected=replace(EXPECTED, paid_amount=Decimal(1)))
    assert await run.apply(drifted) == DeductionRefused("DRIFT", None)
    assert (run.bookings, len(run.calls)) == (0, 1)

  async def test_a_dry_run_that_errors_books_nothing_stage_check(self, run: Run) -> None:
    error = RpcError("connection reset", "08006")
    run.answers[1] = error
    assert await run.apply() == DeductionFailed("check", error, None)
    assert (run.bookings, len(run.calls)) == (0, 1)

  async def test_reuses_the_voucher_an_earlier_run_posted_instead_of_booking_another(self, run: Run) -> None:
    earlier = str(await run.case.voucher())
    outcome = await run.apply(run.plan(reuse_voucher_id=earlier))
    assert isinstance(outcome, DeductionApplied)
    assert (outcome.applied, outcome.journal_entry_id) == (True, earlier)
    assert run.bookings == 0
    assert [(call["dry_run"], call["journal_entry_id"]) for call in run.calls] == [(True, None), (False, earlier)]

  async def test_a_concurrent_booking_the_index_refuses_uses_the_live_voucher(self, run: Run) -> None:
    """The engine's own error for the second voucher of one invoice, not a made-up one."""
    winner = str(await run.case.voucher())
    outcome = await run.apply()
    assert isinstance(outcome, DeductionApplied)
    assert (run.bookings, outcome.journal_entry_id) == (1, winner)
    assert [str(entry) for entry in await run.vouchers()] == [winner]

  @pytest.mark.parametrize(
    "duplicate",
    [
      BookkeepingDatabaseError("create_draft_entry", "duplicate key value", "23505"),
      BookkeepingDatabaseError("commit_entry", INDEX_MESSAGE),
      RuntimeError(INDEX_MESSAGE),
    ],
    ids=["a unique violation (23505)", "the reclassification index in the cause", "the index in a plain error"],
  )
  async def test_on_a_duplicate_voucher_looks_up_the_live_one_and_uses_it(self, run: Run, duplicate: Exception) -> None:
    # Another invoice's voucher is never this one's.
    await run.case.voucher(number=9, source_id=uuid4())
    winner = str(await run.case.voucher())
    run.refuse_booking(duplicate)
    outcome = await run.apply()
    assert isinstance(outcome, DeductionApplied)
    assert outcome.journal_entry_id == winner
    assert (run.calls[1]["dry_run"], run.calls[1]["journal_entry_id"]) == (False, winner)

  async def test_a_duplicate_whose_live_voucher_cannot_be_found_fails_at_book_and_writes_nothing(self, run: Run) -> None:
    duplicate = BookkeepingDatabaseError("create_draft_entry", "duplicate key value", "23505")
    run.refuse_booking(duplicate)
    assert await run.apply() == DeductionFailed("book", duplicate, None)
    assert len(run.calls) == 1

  async def test_an_engine_error_that_is_not_a_duplicate_fails_at_book_without_a_write(self, run: Run) -> None:
    outcome = await run.apply(booking_date="2031-10-14")
    assert isinstance(outcome, DeductionFailed)
    assert (outcome.stage, outcome.journal_entry_id) == ("book", None)
    assert str(outcome.error) == "No open fiscal period found for booking date 2031-10-14"
    assert len(run.calls) == 1
    assert await run.vouchers() == []

  async def test_sends_the_encrypted_personnummer_and_its_last_four_digits_never_the_plain_one(self, run: Run) -> None:
    plan = run.plan()
    await run.apply(plan)
    assert len(run.calls) == 2
    for call in run.calls:
      deduction = call["deduction"]
      assert decrypt_personnummer(deduction.personnummer_encrypted) == BUYER_12
      assert (deduction.personnummer_last4, deduction.deduction_type, deduction.deduction_total, deduction.paid_on) == ("1212", "rut", 3750, None)
      assert deduction.items == plan.items
      assert (call["expected"], call["trail"]) == (plan.expected, TRAIL)
      assert BUYER_12 not in repr(call)
    invoice = await run.case.invoice()
    assert (invoice["deduction_personnummer_encrypted"], invoice["deduction_personnummer_last4"]) == (
      run.calls[1]["deduction"].personnummer_encrypted,
      "1212",
    )
    [event] = await run.case.events()
    assert "1212" not in repr({k: v for k, v in event.payload.items() if k != "journal_entry_id"})
    assert await scalar(run.session, "SELECT correlation_id::text FROM processing_history WHERE aggregate_id = :i", i=run.case.invoice_id) == CORRELATION

  async def test_an_rpc_error_after_the_voucher_reports_stage_apply_with_the_voucher_id(self, run: Run) -> None:
    error = RpcError("deadlock detected", "40P01")
    run.answers[2] = error
    outcome = await run.apply()
    [voucher] = await run.vouchers()
    assert outcome == DeductionFailed("apply", error, str(voucher))

  async def test_a_refusal_after_the_voucher_keeps_the_voucher_id_for_the_next_run(self, run: Run) -> None:
    run.answers[2] = MigratedDeductionResult(ok=False, code="VOUCHER_INVALID")
    outcome = await run.apply()
    [voucher] = await run.vouchers()
    assert outcome == DeductionRefused("VOUCHER_INVALID", str(voucher))


@pytest.mark.asyncio
class TestRepairMigratedInvoiceStatus:
  def plan(self, run: Run) -> StatusOnlyPlan:
    return StatusOnlyPlan(str(run.case.invoice_id), replace(EXPECTED, paid_amount=Decimal(1000)))

  async def test_calls_the_rpc_with_no_deduction_no_voucher_and_no_dry_run(self, run: Run) -> None:
    run.case = await seed_case(run.session, paid=1000)
    plan = self.plan(run)
    outcome = await repair_migrated_invoice_status(run.session, run.case.s.company_id, plan, TRAIL)
    assert outcome == DeductionApplied(applied=True, status="partially_paid", remaining_amount=Decimal(9000), journal_entry_id=None)
    [call] = run.calls
    assert (call["expected"], call["deduction"], call["journal_entry_id"], call["dry_run"], call["trail"]) == (plan.expected, None, None, False, TRAIL)
    assert run.bookings == 0

  async def test_returns_the_refusal_code(self, run: Run) -> None:
    unpaid = StatusOnlyPlan(str(run.case.invoice_id), EXPECTED)
    assert await repair_migrated_invoice_status(run.session, run.s.company_id, unpaid, TRAIL) == DeductionRefused("STATUS_NOT_REPAIRABLE", None)

  async def test_reports_an_rpc_error_at_stage_apply(self, run: Run) -> None:
    error = RpcError("boom")
    run.answers[1] = error
    assert await repair_migrated_invoice_status(run.session, run.s.company_id, self.plan(run), TRAIL) == DeductionFailed("apply", error, None)


@pytest.mark.asyncio
class TestEnsureDeductionAccounts:
  async def test_activates_1510_and_1513(self, session: AsyncSession) -> None:
    case = await seed_case(session)
    await insert_accounts(session, case.s.company_id, case.s.user_id, "1510", inactive=("1510",))
    ctx = LedgerOperationContext(session=session, company_id=case.s.company_id, log=structlog.get_logger("test"), user_id=case.s.user_id)
    assert await ensure_deduction_accounts(ctx) is True
    active = await session.execute(
      text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND is_active ORDER BY account_number"), {"c": case.s.company_id}
    )
    assert list(active.scalars()) == ["1510", "1513"]

  async def test_answers_false_when_the_activation_fails(self, session: AsyncSession) -> None:
    case = await seed_case(session)
    await session.execute(text("ALTER TABLE chart_of_accounts RENAME TO chart_of_accounts_gone"))
    ctx = LedgerOperationContext(session=session, company_id=case.s.company_id, log=structlog.get_logger("test"), user_id=case.s.user_id)
    assert await ensure_deduction_accounts(ctx) is False
