"""Port of src/lib/expenses/__tests__/expense-claim-actions.test.ts (3): the staged preview of an expense claim names the
receipt the registration attaches (crm#2018). The TS queued the inbox item, document and company reads and mocked the
period lock and the engine; here they are real rows."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent import service as agent
from api.bookkeeping import engine
from api.bookkeeping.service import AccountsNotInChartError, BookingReviewRequiredError
from api.expenses import claim_actions, claims_service
from api.expenses.claim_actions import ExpenseOperationContext, create_expense_claim, get_expense_claim, match_expense_payout, record_expense_payout
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_document, insert_inbox_item, insert_transaction
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.integrity.test_pg_utlagg_via_lon import insert_line, insert_run, insert_sre
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.test_expense_claim_routes import insert_claim
from api.tests.purchasing.test_mileage_routes import insert_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

INPUT: dict[str, Any] = {
  "description": "Toner",
  "expense_date": "2026-11-16",
  "amount": 329,
  "vat_amount": 65.8,
  "currency": "SEK",
  "expense_account": "5460",
  "claimant_name": "Joakim",
}


@pytest_asyncio.fixture
async def ctx(session: AsyncSession, company: UUID, user: User) -> ExpenseOperationContext:
  await insert_period(session, company, user.id)
  await insert_accounts(session, company, user.id, "5460", "2641", "2893")
  return ExpenseOperationContext(session=session, company_id=company, user_id=user.id, log=get_logger())


async def preview_of(ctx: ExpenseOperationContext, **underlag: Any) -> dict[str, Any]:
  outcome = await create_expense_claim(ctx, {**INPUT, **underlag}, dry_run=True)
  assert outcome.ok, outcome
  assert outcome.dry_run
  return outcome.preview


class TestCreateExpenseClaimDryRun:
  async def test_previews_the_inbox_items_own_document_as_the_receipt(
    self, ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The approver saw document_id null for a claim staged with inbox_item_id only, and the verifikat was posted without
    # underlag.
    document = await insert_document(session, company, user.id)
    item = await insert_inbox_item(session, company, user.id, document_id=document)
    preview = await preview_of(ctx, inbox_item_id=str(item))
    assert (preview["document_id"], preview["inbox_item_id"]) == (str(document), str(item))

  async def test_previews_document_id_for_a_claim_without_an_inbox_item(
    self, ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    document = await insert_document(session, company, user.id)
    preview = await preview_of(ctx, document_id=str(document))
    assert (preview["document_id"], preview["inbox_item_id"]) == (str(document), None)

  async def test_still_refuses_an_inbox_item_that_is_booked_already(
    self, ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier = (
      await session.execute(
        text("INSERT INTO suppliers (user_id, company_id, name, supplier_type) VALUES (:u, :c, 'Toner AB', 'swedish_business') RETURNING id"),
        {"u": user.id, "c": company},
      )
    ).scalar_one()
    invoice = (
      await session.execute(
        text(
          "INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)"
          + " VALUES (:u, :c, :s, 1, 'T-1', '2026-11-16', '2026-12-16') RETURNING id"
        ),
        {"u": user.id, "c": company, "s": supplier},
      )
    ).scalar_one()
    item = await insert_inbox_item(session, company, user.id, created_supplier_invoice_id=invoice)
    outcome = await create_expense_claim(ctx, {**INPUT, "inbox_item_id": str(item)}, dry_run=True)
    assert not outcome.ok
    assert outcome.code == "INBOX_ITEM_ALREADY_BOOKED"
    assert outcome.details == {"inbox_item_id": str(item), "supplier_invoice_id": str(invoice)}

  async def test_a_failed_inbox_item_read_answers_the_generic_error(self, ctx: ExpenseOperationContext) -> None:
    # Python-only: the read's error dict reaches the door as an exception.
    outcome = await create_expense_claim(ctx, {**INPUT, "inbox_item_id": "not-a-uuid"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "UNKNOWN_ERROR")
    assert isinstance(outcome.error, Exception)


# Python-only from here: the head's other changes to expense-claim-actions.ts, which its own test file does not cover.


async def claim_on_payslip(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  claim = await insert_claim(session, company, user)
  run = await insert_run(session, company, user.id, month=10)
  await insert_line(
    session, await insert_sre(session, run, await insert_employee(session, company, user), company), company, amount=Decimal(500), claim_id=claim
  )
  return claim, run


class TestExpenseClaimPayslip:
  async def test_the_public_claim_names_the_salary_run_that_repays_it(
    self, ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    claim, run = await claim_on_payslip(session, company, user)
    other = await insert_claim(session, company, user)
    one = await get_expense_claim(ctx, str(claim))
    assert one.ok and one.data["salary_run_id"] == str(run)
    unpaid = await get_expense_claim(ctx, str(other))
    assert unpaid.ok and unpaid.data["salary_run_id"] is None

  async def test_a_payout_preview_of_a_claim_on_a_payslip_names_the_run(
    self, ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    claim, run = await claim_on_payslip(session, company, user)
    outcome = await record_expense_payout(ctx, {"claim_ids": [str(claim)], "payout_date": "2026-09-10", "cash_account": "1930"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "EXPENSE_PAYOUT_ON_PAYSLIP")
    assert outcome.details == {"claim_id": str(claim), "salary_run_id": str(run), "salary_run_status": "draft"}


class TestCreateExpenseClaimRefusals:
  async def test_a_dry_run_refuses_an_account_the_commit_could_not_resolve(self, ctx: ExpenseOperationContext) -> None:
    outcome = await create_expense_claim(ctx, {**INPUT, "expense_account": "5999"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "ACCOUNTS_NOT_IN_CHART")
    assert isinstance(outcome.error, AccountsNotInChartError)
    assert outcome.error.accountNumbers == ["5999"]

  async def test_the_preview_names_the_expense_account(self, ctx: ExpenseOperationContext) -> None:
    assert (await preview_of(ctx))["expense_account"] == "5460"

  async def test_a_booking_that_must_be_reviewed_answers_booking_review_required(self, ctx: ExpenseOperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    async def create(*_args: Any) -> Any:
      raise BookingReviewRequiredError()

    monkeypatch.setattr(engine, "create_journal_entry", create)
    outcome = await create_expense_claim(ctx, INPUT)
    assert (outcome.ok, outcome.code) == (False, "BOOKING_REVIEW_REQUIRED")

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_the_pair_guards_sentence_reaches_the_caller(
    self, ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, dry_run: bool
  ) -> None:
    async def refuse_when_pair_booked(*_args: Any) -> dict[str, Any]:
      return {"ok": False, "code": "INBOX_ITEM_PAIR_ALREADY_BOOKED", "details": {"voucher": "A66"}, "message_sv": "Bokfört på A66.", "message_en": "On A66."}

    monkeypatch.setattr(agent, "refuse_when_pair_booked", refuse_when_pair_booked)
    item = await insert_inbox_item(session, company, user.id)
    outcome = await create_expense_claim(ctx, {**INPUT, "inbox_item_id": str(item)}, dry_run=dry_run)
    assert (outcome.ok, outcome.code, outcome.message_sv) == (False, "INBOX_ITEM_PAIR_ALREADY_BOOKED", "Bokfört på A66.")


async def test_a_matched_payout_carries_the_bank_rows_underlag_to_its_verifikat(
  ctx: ExpenseOperationContext, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  cash_account = await insert_cash_account(session, company)
  row = await insert_transaction(session, company, user.id, amount=-500, tx_date=date(2026, 9, 10), cash_account_id=cash_account)
  carried: list[tuple[Any, ...]] = []

  async def create_payout_batch(*_args: Any) -> dict[str, Any]:
    return {"batch_id": "batch-1", "journal_entry_id": "je-1", "voucher_number": 12, "total_sek": 500, "claim_count": 1}

  async def propagate(_session: Any, company_id: Any, transaction_id: Any, entry_id: Any) -> None:
    carried.append((str(company_id), str(transaction_id), entry_id))

  monkeypatch.setattr(claims_service, "create_payout_batch", create_payout_batch)
  monkeypatch.setattr(claim_actions, "propagate_underlag_for_booked_transaction", propagate)
  outcome = await match_expense_payout(ctx, {"transaction_id": str(row), "claim_ids": ["22222222-2222-4222-8222-222222222222"]})
  assert outcome.ok, outcome
  assert carried == [(str(company), str(row), "je-1")]
