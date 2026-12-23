"""What POST /transactions/{id}/match-invoice asks through book_customer_bank_match, ported ahead of its owners by
banking.delta.02: invoiceDocumentRefusal
(invoice-document-refusal.test.ts), paidLinesOreLeft (apply-invoice-payment.test.ts), the unattended ceiling and filed VAT
refusals of a match, and the befarad kundförlust hook. The owners port the rest of those files' cases.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub
from api.invoices import book_customer_bank_match as match_module
from api.invoices import customer_loss_doubtful
from api.invoices.apply_invoice_payment import paid_lines_ore_left
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row
from api.tests.banking.match_fakes import Recorder, insert_invoice, recorder
from api.tests.banking.test_transaction_match_invoice_route import MI, accrual, mi, tx
from api.transactions import batch_allocation_events
from api.transactions.invoice_document_refusal import invoice_document_refusal
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["mi", "recorder"]


class TestInvoiceDocumentRefusal:
  @pytest.mark.parametrize(
    ("invoice", "refusal"),
    [
      ({}, None),
      ({"document_type": "invoice", "credit_notes": [{"status": "cancelled"}, {"status": "draft", "creation_complete": False}]}, None),
      ({"document_type": "quote"}, {"code": "MATCH_INVOICE_NOT_INVOICE_TYPE", "details": {"documentType": "quote"}}),
      ({"credited_invoice_id": "inv-0"}, {"code": "MATCH_INVOICE_CREDIT_NOTE"}),
      ({"credit_notes": [{"status": "draft"}]}, {"code": "MATCH_INVOICE_CREDIT_NOTE", "details": {"reason": "active_credit_note"}}),
    ],
  )
  def test_refuses_what_carries_no_receivable(self, invoice: dict[str, Any], refusal: Any) -> None:
    assert invoice_document_refusal(invoice) == refusal


def row(account: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


class TestPaidLinesOreLeft:
  UP = {"total": 999.75, "paid_amount": 0, "remaining_amount": 999.75}
  DOWN = {"total": 1000.4, "paid_amount": 0, "remaining_amount": 1000.4}

  def test_rows_at_the_reskontra_figure_leave_the_ore_the_issue_verifikat_put_on_1510(self) -> None:
    left = paid_lines_ore_left(self.UP, [row("1930", 1000, 0), row("1510", 0, 999.75), row("3740", 0, 0.25)], "SEK", 1000)
    assert left == {"carried": 1000, "cleared": Decimal("999.75"), "left": Decimal("0.25")}
    left = paid_lines_ore_left(self.DOWN, [row("1930", 1000, 0), row("3740", 0.4, 0), row("1510", 0, 1000.4)], "SEK", 1000)
    assert left == {"carried": 1000, "cleared": Decimal("1000.4"), "left": Decimal("-0.4")}

  def test_rows_that_clear_what_1510_carries_leave_nothing(self) -> None:
    assert paid_lines_ore_left(self.UP, [row("1930", 1000, 0), row("1510", 0, 1000)], "SEK", 1000) is None
    assert paid_lines_ore_left(self.UP, [row("1930", 999.75, 0), row("3740", 0.25, 0), row("1510", 0, 1000)], "SEK", 1000) is None

  def test_asks_nothing_when_1510_carries_the_remainder_is_unread_or_the_invoice_is_foreign(self) -> None:
    lines = [row("1930", 1000, 0), row("1510", 0, 500)]
    assert paid_lines_ore_left(self.UP, lines, "SEK", 999.75) is None
    assert paid_lines_ore_left(self.UP, lines, "SEK", None) is None
    assert paid_lines_ore_left(self.UP, lines, "EUR", 1000) is None

  def test_1513_is_never_what_the_lines_clear(self) -> None:
    left = paid_lines_ore_left(self.UP, [row("1510", 0, 999.75), row("1513", 0, 0.25)], "SEK", 1000)
    assert left is not None and left["cleared"] == Decimal("999.75")


@pytest.mark.asyncio
class TestTheMatchBehindTheOtherDoors:
  """bookCustomerBankMatch's refusals no dashboard request reaches: an API key's ceiling, and a match nobody confirmed."""

  async def book(self, session: AsyncSession, company: UUID, user: User, **args: Any) -> tuple[UUID, UUID, dict[str, Any]]:
    t = await tx(session, company, user, 12500)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, invoice_date=date(2024, 6, 1))
    await accrual(session, company)
    ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))
    return t, inv, await match_module.book_customer_bank_match(ctx, {"transactionId": t, "invoiceId": inv, "overrideVia": "test", **args})

  UNATTENDED = {
    "match": {"method": "auto_ocr", "confidence": 0.99, "newState": {"rule": "ocr"}},
    "linkBasis": {"basis": "rule_ocr_reference", "evidence": {"rule_id": "ocr"}},
  }

  async def test_a_key_above_its_ceiling_writes_nothing(self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder) -> None:
    actor = CommitActor("api_key", "Nyckel", Decimal(12499))
    _, inv, outcome = await run_with_actor(actor, lambda: self.book(session, company, user))
    assert (outcome["ok"], outcome["code"]) == (False, "UNATTENDED_COMMIT_LIMIT_EXCEEDED")
    assert mi.created == []
    assert (await fetch_row(session, "invoices", inv))["status"] == "sent"

  async def test_a_key_within_its_ceiling_books_and_the_link_is_client_asserted(
    self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    actor = CommitActor("api_key", "Nyckel", Decimal(12500))
    t, _, outcome = await run_with_actor(actor, lambda: self.book(session, company, user))
    assert outcome["ok"] is True, outcome
    assert (await fetch_row(session, "transactions", t))["link_basis"] == "client_asserted"

  async def test_an_unattended_match_is_refused_over_a_filed_vat_period(
    self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked = []

    async def filed(_session: Any, _company: Any, posting: Any, subject: str) -> Any:
      asked.append((posting["entry_date"], subject))
      return {"code": "VAT_PERIOD_FILED", "details": {"period": "2024-06"}}

    monkeypatch.setattr(match_module, "filed_period_voucher_warning", filed)
    *_, outcome = await self.book(session, company, user, unattended=self.UNATTENDED)
    assert outcome["code"] == "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD"
    assert outcome["details"] == {"entry_date": "2024-06-15", "period": "2024-06"}
    assert asked == [("2024-06-15", "bank_row")]
    assert mi.created == []

  async def test_an_unattended_match_logs_its_own_method_and_basis_on_every_link(
    self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def unfiled(*_args: Any) -> None:
      return None

    monkeypatch.setattr(match_module, "filed_period_voucher_warning", unfiled)
    t, inv, outcome = await self.book(session, company, user, unattended=self.UNATTENDED)
    assert outcome["ok"] is True, outcome
    [(_, _, action, opts)] = recorder.match_log
    assert (action, opts["matchMethod"], opts["matchConfidence"], opts["newState"]["rule"]) == ("auto_matched", "auto_ocr", 0.99, "ocr")
    bank_row = await fetch_row(session, "transactions", t)
    assert (bank_row["link_basis"], bank_row["link_evidence"]) == ("rule_ocr_reference", {"rule_id": "ocr"})
    payment = (await session.execute(text("SELECT source, link_basis, link_evidence FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).one()
    assert tuple(payment) == ("bank", "rule_ocr_reference", {"rule_id": "ocr"})


@pytest.mark.asyncio
class TestReleaseDoubtfulReserveAfterChange:
  async def test_only_an_invoice_with_a_kundforlust_decision_goes_on_to_the_release(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    params = {"invoiceId": inv, "entryDate": "2026-05-01", "trigger": "payment"}
    await customer_loss_doubtful.release_doubtful_reserve_after_change(session, company, user.id, params)

    await session.execute(
      text("""
        INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, journal_entry_id, reason, decided_by)
        VALUES (gen_random_uuid(), :c, :i, 'doubtful', '2026-04-01', 100, 100, 0, :e, 'Befarad', :u)
      """),
      {"c": company, "i": inv, "e": await posted_entry(session, company, user), "u": user.id},
    )
    with pytest.raises(PortStub):
      await customer_loss_doubtful.release_doubtful_reserve_after_change(session, company, user.id, params)

  async def test_a_batch_allocation_releases_the_reserve_of_each_customer_invoice_it_paid(
    self, session: AsyncSession, company: UUID, user: User, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    released = []

    async def release(_session: Any, company_id: Any, user_id: Any, params: dict[str, Any]) -> None:
      released.append((company_id, user_id, params))

    monkeypatch.setattr(batch_allocation_events, "release_doubtful_reserve_after_change", release)
    t = await tx(session, company, user, 1500)
    inv = await insert_invoice(session, company, user.id, status="partially_paid")
    row_date = (await fetch_row(session, "transactions", t))["date"]
    allocations = [
      {"kind": "customer_invoice", "invoice_id": str(inv), "status": "partially_paid", "amount": 1000},
      {"kind": "supplier_invoice", "supplier_invoice_id": str(uuid4()), "status": "paid", "amount": 500},
    ]
    params = {"companyId": company, "userId": user.id, "transactionId": t, "allocations": allocations}
    await batch_allocation_events.emit_batch_allocation_events(session, params, structlog.get_logger("test"))
    assert released == [(company, user.id, {"invoiceId": str(inv), "entryDate": str(row_date), "trigger": "payment"})]
