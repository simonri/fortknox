"""Port of src/lib/expenses/__tests__/expense-claim-actions.test.ts (3): the staged preview of an expense claim names the
receipt the registration attaches (crm#2018). The TS queued the inbox item, document and company reads and mocked the
period lock and the engine; here they are real rows."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.logger import create_logger
from api.expenses.claim_actions import ExpenseOperationContext, create_expense_claim
from api.models.user import User
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.ledger.conftest import insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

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
  return ExpenseOperationContext(session=session, company_id=company, user_id=user.id, log=create_logger("test"))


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
