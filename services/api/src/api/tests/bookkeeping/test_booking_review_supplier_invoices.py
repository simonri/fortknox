"""Port of src/lib/booking-review/__tests__/supplier-invoices.test.ts: hard blocks on supplier invoices and Inkorg
documents (accounted#145), what the doors judge before the database does. The judge of a staged supplier invoice and the
approval are agent's (lib/pending-operations), so their cases wait for its stubs. The database side is
tests/pg/booking-review-supplier-invoices.pg.test.ts (purchasing)."""

from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service as operations
from api.agent.pending.commit import dispatch
from api.bookkeeping.booking_review import BOOKING_REVIEW_SOURCES
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.service import BookingReviewLimitError, BookingReviewRequiredError
from api.models.user import User
from api.operations.registry import operation_for_pending_type
from api.tests.bookkeeping.booking_review_rows import clear_rules, insert_rule
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_judges_bank_rows_supplier_invoices_inkorg_documents_and_utlagg_nothing_else() -> None:
  # The list the TS's SQL booking_review_entry_matches held (migration 20261109170100).
  assert sorted(source_type for source_type, source in BOOKING_REVIEW_SOURCES.items() if source is not None) == [
    "bank_transaction",
    "expense_claim",
    "inbox_item",
    "manual",
    "supplier_invoice_cash_payment",
    "supplier_invoice_registered",
  ]
  assert BOOKING_REVIEW_SOURCES["supplier_invoice_paid"] is None
  assert BOOKING_REVIEW_SOURCES["invoice_created"] is None


async def supplier(session: AsyncSession, user: User, company: UUID, name: str = "Spotify AB", supplier_type: str = "swedish_business") -> str:
  row = await session.execute(
    text("INSERT INTO suppliers (company_id, user_id, name, supplier_type) VALUES (:c, :u, :n, :t) RETURNING id"),
    {"c": company, "u": user.id, "n": name, "t": supplier_type},
  )
  return str(row.scalar_one())


def staged(supplier_id: str, preview: dict[str, Any] | None = None, **params: Any) -> dict[str, Any]:
  """What gnubok_create_supplier_invoice_from_inbox stages for a 1 250 kr software invoice."""
  return {
    "operation_type": "create_supplier_invoice_from_inbox",
    "params": {
      "inbox_item_id": str(uuid4()),
      "supplier_id": supplier_id,
      "supplier_invoice_number": "F-1",
      "invoice_date": "2026-10-20",
      "due_date": "2026-11-19",
      "currency": "SEK",
      "exchange_rate": None,
      "vat_treatment": "standard_25",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "items": [{"description": "Licens", "account_number": "6540", "line_total": 1000, "vat_rate": 0.25, "vat_amount": 250}],
      **params,
    },
    "preview_data": preview or {"will_post_journal_entry": True},
  }


REVERSE: dict[str, Any] = {
  "vat_treatment": "reverse_charge",
  "reverse_charge_kind": "eu_services",
  "vat_amount": 0,
  "total": 1000,
  "items": [{"description": "Licens", "account_number": "6540", "line_total": 1000, "vat_rate": 0, "vat_amount": 0, "reverse_charge_rate": 0.25}],
}


class TestStagedBookingReview:
  async def judge(self, session: AsyncSession, user: User, company: UUID, op: dict[str, Any], **criteria: Any) -> int:
    await clear_rules(session, company, user.id)
    await insert_rule(session, company, user.id, **criteria)
    review = await operations.staged_booking_review(session, company, op)
    return len(review.matched) if review is not None else 0

  async def test_names_the_rule_its_supplier_matches_and_the_invoice_total_as_the_amount(self, session: AsyncSession, user: User, company: UUID) -> None:
    rule = await insert_rule(session, company, user.id, counterparty_key="spotify")
    review = await operations.staged_booking_review(session, company, staged(await supplier(session, user, company)))
    assert (review.matched, review.amount_sek) == ([rule], 1250)

  async def test_judges_the_lines_its_registration_books_its_vat_and_the_total_in_sek_at_the_staged_rate(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    swedish = await supplier(session, user, company)
    op = staged(swedish)
    assert await self.judge(session, user, company, op, accounts=["6540"]) == 1
    assert await self.judge(session, user, company, op, accounts=["2440"]) == 1
    assert await self.judge(session, user, company, op, accounts=["5410"]) == 0
    assert await self.judge(session, user, company, op, vat_treatment="standard_25") == 1
    assert await self.judge(session, user, company, op, vat_treatment="reverse_charge") == 0
    euro = staged(swedish, currency="EUR", exchange_rate=11.5, total=100)
    assert await self.judge(session, user, company, euro, amount_from_sek=1150) == 1
    assert await self.judge(session, user, company, euro, amount_from_sek=1151) == 0
    reverse = staged(await supplier(session, user, company, supplier_type="eu_business"), **REVERSE)
    assert await self.judge(session, user, company, reverse, vat_treatment="reverse_charge") == 1
    assert await self.judge(session, user, company, reverse, vat_treatment="standard_25") == 0

  async def test_judges_the_items_as_the_executor_stores_them(self, session: AsyncSession, user: User, company: UUID) -> None:
    # No staged treatment from an EU supplier: omvänd betalningsskyldighet, as the executor resolves it.
    unstated = staged(await supplier(session, user, company, supplier_type="eu_business"))
    del unstated["params"]["vat_treatment"]
    assert await self.judge(session, user, company, unstated, vat_treatment="reverse_charge") == 1
    # A company that is not VAT-registered books the seller's moms as cost: no 25 % moms to block.
    op = staged(await supplier(session, user, company))
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, vat_registered) VALUES (:u, :c, false)
        ON CONFLICT (company_id) DO UPDATE SET vat_registered = false
      """),
      {"u": user.id, "c": company},
    )
    assert await self.judge(session, user, company, op, vat_treatment="standard_25") == 0
    assert await self.judge(session, user, company, op, vat_treatment="none") == 1

  async def test_makes_a_foreign_invoice_without_a_rate_wait_for_a_person_while_the_company_has_blocks(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_rule(session, company, user.id, accounts=["5410"])
    review = await operations.staged_booking_review(session, company, staged(await supplier(session, user, company), currency="EUR", exchange_rate=None))
    assert (review.matched, review.amount_sek) == ([], 1250)

  async def test_is_none_when_it_books_nothing_now_for_another_supplier_or_without_rules(self, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_rule(session, company, user.id, counterparty_key="spotify")
    spotify = await supplier(session, user, company)
    telia = await supplier(session, user, company, "Telia Sverige AB")
    for op in (staged(spotify, {"will_post_journal_entry": False}), staged(spotify, mode="register_booked"), staged(telia)):
      assert await operations.staged_booking_review(session, company, op) is None
    await clear_rules(session, company, user.id)
    assert await operations.staged_booking_review(session, company, staged(spotify)) is None


class TestAnApprovalTheDatabaseRefusesForABlock:
  @pytest.mark.parametrize(
    ("error", "code"),
    [
      pytest.param(BookingReviewRequiredError("je-1"), "BOOKING_REVIEW_WEB_ONLY", id="a booking a block holds"),
      pytest.param(BookingReviewLimitError(1250, 1000), "BOOKING_REVIEW_LIMIT", id="a reviewer below the limit"),
    ],
  )
  async def test_goes_back_to_pending_never_rejected(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch, error: Exception, code: str
  ) -> None:
    async def refused(*_args: Any, **_kwargs: Any) -> OperationOutcome:
      return OperationOutcome(ok=False, code="SI_BOOK_FAILED", error=error)

    # vi.mock('@/lib/operations/registry'): the deferred Bokför, whose booking the database refuses for a block.
    operation = replace(operation_for_pending_type("book_supplier_invoice"), run=refused)  # type: ignore[type-var]
    monkeypatch.setattr(dispatch, "operation_for_pending_type", lambda _type: operation)
    op_id = (
      await session.execute(
        text("""
          INSERT INTO pending_operations (company_id, user_id, operation_type, status, title, params, preview_data, actor_type,
                                          actor_label, risk_level)
          VALUES (:c, :u, 'book_supplier_invoice', 'pending', 'Bokför leverantörsfaktura',
                  '{"supplier_invoice_id": "3f1c2b7e-4a7d-4f4e-9d59-0b6c1d2e3f40"}', '{}',
                  'mcp_oauth', 'Claude', 'high')
          RETURNING id
        """),
        {"c": company, "u": user.id},
      )
    ).scalar_one()
    op = dict((await session.execute(text("SELECT * FROM pending_operations WHERE id = :id"), {"id": op_id})).mappings().one())
    result = await operations.commit_pending_operation(session, user.id, company, op, commit_method="user_accept", actor={"type": "user"})
    assert (result["status"], result["code"], result["http_status"], result["operation_status"]) == ("failed", code, 403, "pending")
    assert (await session.execute(text("SELECT status FROM pending_operations WHERE id = :id"), {"id": op_id})).scalar_one() == "pending"
