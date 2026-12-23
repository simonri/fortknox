"""Ports of three src/lib/invoices/__tests__ files the mark-paid door brought early (invoicing.delta.03):

  credit-note-refund-plan.test.ts (18)   api.invoices.credit_note_refund_plan
  invoice-payable.test.ts (10)           api.invoices.invoice_payable
  active-credit-note.test.ts (4)         api.invoices.active_credit_note, over real invoices rows

TestRefundPaysWhat1510Carries has no TS counterpart in them: refund_credit_note over a real credit note whose verifikat
booked the öresavrundning (refund-credit-note.test.ts itself is invoicing.api.26's)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import active_credit_note
from api.invoices.active_credit_note import invoice_has_active_credit_note
from api.invoices.credit_note_refund_plan import (
  CreditNoteRefundPlan,
  RefundRefusal,
  credit_note_booked_ore,
  credit_note_refunded_amount,
  plan_credit_note_refund,
  refund_ledger_amount,
)
from api.invoices.invoice_payable import invoice_payable_refusal
from api.invoices.refund_credit_note import RefundRecorded, refund_credit_note
from api.invoices.rows import select_one
from api.models.user import User
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.deferred_invoices import deferring_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

D = Decimal
PAID_IN_FULL = {"total": 10000, "paid_amount": 10000}


def credit_note(**over: Any) -> dict[str, Any]:
  return {"status": "sent", "total": -10000, "paid_amount": None, "currency": "SEK", "journal_entry_id": "je-credit", "deduction_total": 0, **over}


def owed(plan: CreditNoteRefundPlan | RefundRefusal) -> Decimal:
  assert isinstance(plan, CreditNoteRefundPlan), plan
  return plan.owed


class TestCreditNoteRefundedAmount:
  def test_reads_what_the_refund_door_paid_back_on_a_linked_credit_note(self) -> None:
    assert credit_note_refunded_amount({"credited_invoice_id": "inv-1", "paid_amount": -500}) == 500
    assert credit_note_refunded_amount({"credited_invoice_id": "inv-1", "paid_amount": None}) == 0

  def test_is_nothing_on_a_note_imported_without_a_link(self) -> None:
    assert credit_note_refunded_amount({"credited_invoice_id": None, "paid_amount": -500}) == 0


class TestPlanCreditNoteRefund:
  def test_owes_the_whole_credit_when_the_original_was_paid_in_full(self) -> None:
    assert plan_credit_note_refund(credit_note(), PAID_IN_FULL) == CreditNoteRefundPlan(owed=D(10000), refunded=D(0), settles_credit=True)

  def test_owes_only_what_was_paid_when_the_original_was_paid_in_part(self) -> None:
    # The rest of the credit cancels what is still open on the original.
    assert plan_credit_note_refund(credit_note(), {"total": 10000, "paid_amount": 7000}) == CreditNoteRefundPlan(D(7000), D(0), settles_credit=False)

  def test_owes_nothing_when_the_original_was_never_paid(self) -> None:
    refusal = plan_credit_note_refund(credit_note(), {"total": 10000, "paid_amount": 0})
    assert refusal == RefundRefusal("CREDIT_NOTE_REFUND_NOTHING_OWED", {"refunded": 0, "credit_used": 0})

  def test_owes_the_rest_after_a_part_refund_and_nothing_after_the_full_one(self) -> None:
    assert plan_credit_note_refund(credit_note(paid_amount=-4000), PAID_IN_FULL) == CreditNoteRefundPlan(D(6000), D(4000), settles_credit=True)
    refusal = plan_credit_note_refund(credit_note(paid_amount=-10000), PAID_IN_FULL)
    assert isinstance(refusal, RefundRefusal)
    assert refusal.code == "CREDIT_NOTE_REFUND_NOTHING_OWED"

  def test_takes_off_the_credit_a_set_off_already_used(self) -> None:
    assert owed(plan_credit_note_refund(credit_note(), PAID_IN_FULL, 2500)) == 7500
    refusal = plan_credit_note_refund(credit_note(), PAID_IN_FULL, 10000)
    assert refusal == RefundRefusal("CREDIT_NOTE_REFUND_NOTHING_OWED", {"refunded": 0, "credit_used": 10000})

  def test_reads_amounts_to_the_ore(self) -> None:
    assert owed(plan_credit_note_refund(credit_note(total="-1.25"), {"total": "1.25", "paid_amount": "1.25"})) == D("1.25")

  @pytest.mark.parametrize(
    ("over", "reason"),
    [
      pytest.param({"status": "draft"}, "not_issued", id="draft"),
      pytest.param({"status": "cancelled"}, "not_issued", id="cancelled"),
      pytest.param({"status": "credited"}, "not_issued", id="an_imported_settled_credit_note"),
      pytest.param({"journal_entry_id": None}, "not_booked", id="no_verifikat"),
      pytest.param({"currency": "EUR"}, "foreign_currency", id="a_foreign_currency"),
      pytest.param({"deduction_total": 3000}, "rot_rut", id="rot_rut"),
    ],
  )
  def test_refuses(self, over: dict[str, Any], reason: str) -> None:
    assert plan_credit_note_refund(credit_note(**over), PAID_IN_FULL) == RefundRefusal("CREDIT_NOTE_REFUND_UNSUPPORTED", {"reason": reason})

  def test_refuses_without_the_original(self) -> None:
    assert plan_credit_note_refund(credit_note(), None) == RefundRefusal("CREDIT_NOTE_REFUND_UNSUPPORTED", {"reason": "no_original"})


def rows(*specs: tuple[str, Any, Any]) -> list[dict[str, Any]]:
  return [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in specs]


def credit_lines(receivable_credit: float, ore_debit: float) -> list[dict[str, Any]]:
  return rows(("1510", 0, receivable_credit), ("3001", 799.8, 0), ("2611", 199.95, 0), ("3740", ore_debit, 0))


class TestCreditNoteBookedOre:
  def test_reads_the_ore_a_credit_rounded_up_booked(self) -> None:
    assert credit_note_booked_ore(-999.75, credit_lines(1000, 0.25)) == D("0.25")

  def test_reads_the_ore_a_credit_rounded_down_booked(self) -> None:
    lines = rows(("1510", D(0), D(1000)), ("3001", D("800.2"), D(0)), ("2611", D("200.05"), D(0)), ("3740", D(0), D("0.25")))
    assert credit_note_booked_ore("-1000.25", lines) == D("-0.25")

  def test_is_0_for_a_credit_note_booked_at_its_exact_total(self) -> None:
    assert credit_note_booked_ore(-999.75, rows(("1510", 0, 999.75), ("3001", 799.8, 0), ("2611", 199.95, 0))) == 0

  def test_is_0_when_1510_and_3740_disagree(self) -> None:
    # 1510 credited 1 000 but the 0,25 went to revenue, not 3740.
    assert credit_note_booked_ore(-999.75, credit_lines(1000, 0)) == 0
    # A krona or more is never rounding.
    assert credit_note_booked_ore(-998.75, credit_lines(1000, 1.25)) == 0


class TestRefundLedgerAmount:
  def test_pays_back_what_1510_carries_when_the_refund_settles_the_credit(self) -> None:
    assert refund_ledger_amount(D("999.75"), True, D("0.25")) == 1000
    assert refund_ledger_amount(D("1000.25"), True, D("-0.25")) == 1000

  def test_never_pays_out_below_zero(self) -> None:
    assert refund_ledger_amount(D("0.25"), True, D("-0.25")) == 0

  def test_pays_back_the_reskontra_figure_when_nothing_was_booked_on_3740(self) -> None:
    assert refund_ledger_amount(D("999.75"), True, D(0)) == D("999.75")

  def test_leaves_the_ore_to_the_credit_that_cancels_an_original_still_open(self) -> None:
    # Original 999,75 issued at 1 000 and paid 500: 1510 carries 500 for it, the credit 1 000; the pair leaves 500 to pay
    # back, owed by the reskontra too.
    assert refund_ledger_amount(D(500), False, D("0.25")) == 500

  def test_takes_the_ore_with_the_last_part_refund(self) -> None:
    plan = plan_credit_note_refund(credit_note(total=-999.75, paid_amount=-400), {"total": 999.75, "paid_amount": 999.75})
    assert plan == CreditNoteRefundPlan(D("599.75"), D(400), settles_credit=True)
    assert refund_ledger_amount(plan.owed, plan.settles_credit, D("0.25")) == 600


@pytest.mark.asyncio
class TestInvoicePayableRefusal:
  @pytest.fixture(autouse=True)
  def reads(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"active": False, "calls": []}

    async def has_active(_session: Any, company_id: Any, invoice_id: Any) -> bool:
      state["calls"].append((company_id, invoice_id))
      return state["active"]

    monkeypatch.setattr(active_credit_note, "invoice_has_active_credit_note", has_active)
    return state

  async def ask(self, session: AsyncSession, on: str = "2026-03-30", **invoice: Any) -> dict[str, Any] | None:
    row = {"id": "inv-1", "status": "sent", "document_type": "invoice", "credited_invoice_id": None, **invoice}
    return await invoice_payable_refusal(session, "company-1", row, on)

  @pytest.mark.parametrize("status", ["sent", "overdue", "partially_paid"])
  async def test_takes_an_open_invoice(self, session: AsyncSession, status: str) -> None:
    assert await self.ask(session, status=status) is None

  async def test_keeps_a_proforma_payable(self, session: AsyncSession) -> None:
    assert await self.ask(session, document_type="proforma") is None

  async def test_refuses_a_kreditfaktura_imported_without_a_link_by_the_one_identity(self, session: AsyncSession) -> None:
    assert await self.ask(session, total=-500) == {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "credit_note"}}

  async def test_takes_a_zero_total_no_credit_note(self, session: AsyncSession) -> None:
    assert await self.ask(session, total=0) is None

  async def test_refuses_a_kreditfaktura_it_is_paid_back_not_paid(self, session: AsyncSession) -> None:
    assert await self.ask(session, credited_invoice_id="inv-0") == {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "credit_note"}}

  async def test_refuses_a_quote_with_its_own_code(self, session: AsyncSession) -> None:
    assert await self.ask(session, document_type="quote") == {"code": "INVOICE_QUOTE_NOT_PAYABLE"}

  async def test_refuses_a_foljesedel(self, session: AsyncSession) -> None:
    assert await self.ask(session, document_type="delivery_note") == {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "delivery_note"}}

  @pytest.mark.parametrize("status", ["draft", "paid", "credited", "cancelled"])
  async def test_refuses_an_invoice_that_is_not_open(self, session: AsyncSession, status: str) -> None:
    assert await self.ask(session, status=status) == {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"currentStatus": status}}

  async def test_refuses_a_date_ahead_of_today(self, session: AsyncSession) -> None:
    refusal = await self.ask(session, "2099-01-01")
    assert refusal is not None
    assert refusal["code"] == "PAYMENT_DATE_IN_FUTURE"

  async def test_refuses_an_invoice_with_an_active_credit_note_and_reads_for_it_only_when_the_rest_holds(
    self, session: AsyncSession, reads: dict[str, Any]
  ) -> None:
    reads["active"] = True
    assert await self.ask(session) == {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "active_credit_note"}}
    assert reads["calls"] == [("company-1", "inv-1")]
    reads["calls"].clear()
    await self.ask(session, status="paid")
    assert reads["calls"] == []


@pytest.mark.asyncio
class TestInvoiceHasActiveCreditNote:
  async def notes(self, session: AsyncSession, company: UUID, user: User, *states: tuple[str, bool]) -> UUID:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number=f"F-{uuid4().hex[:6]}")
    for status, complete in states:
      await insert_invoice(session, company, user.id, status=status, invoice_number=None, credited_invoice_id=invoice, creation_complete=complete)
    return invoice

  async def test_asks_for_the_credit_notes_of_this_invoice_in_this_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await self.notes(session, company, user, ("cancelled", True), ("draft", True))
    other = await self.notes(session, company, user)
    assert await invoice_has_active_credit_note(session, company, invoice) is True
    assert await invoice_has_active_credit_note(session, company, other) is False
    assert await invoice_has_active_credit_note(session, uuid4(), invoice) is False

  @pytest.mark.parametrize(("status", "complete", "active"), [("draft", True, True), ("cancelled", True, False), ("draft", False, False)])
  async def test_counts_a_draft_and_neither_a_cancelled_one_nor_one_that_was_never_finished(
    self, session: AsyncSession, company: UUID, user: User, status: str, complete: bool, active: bool
  ) -> None:
    invoice = await self.notes(session, company, user, (status, complete))
    assert await invoice_has_active_credit_note(session, company, invoice) is active

  async def test_answers_false_without_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert await invoice_has_active_credit_note(session, company, await self.notes(session, company, user)) is False

  async def test_raises_on_a_failed_read(self, session: AsyncSession, company: UUID) -> None:
    with pytest.raises(DBAPIError):
      await invoice_has_active_credit_note(session, company, "not-a-uuid")


@pytest.mark.asyncio
class TestRefundPaysWhat1510Carries:
  """A credit of 999,75 issued as Cr 1510 1 000 / Dr 3740 0,25, its original paid in full."""

  @pytest_asyncio.fixture
  async def note(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    await deferring_company(session, monkeypatch, company, user)
    amounts = {"subtotal": D("799.8"), "vat_amount": D("199.95"), "total": D("999.75")}
    original = await insert_invoice(
      session, company, user.id, status="credited", invoice_number="F-1", paid_amount=D("999.75"), remaining_amount=0, invoice_date=date(2026, 9, 1), **amounts
    )
    period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
    verifikat = await insert_posted_journal_entry(
      session,
      Seeded(user.id, company, period),
      voucher_number=1,
      entry_date=date(2026, 9, 10),
      source_type="credit_note",
      lines=(
        Line("3001", debit_amount=D("799.8")),
        Line("2611", debit_amount=D("199.95")),
        Line("3740", debit_amount=D("0.25")),
        Line("1510", credit_amount=D(1000)),
      ),
    )
    note_id = await insert_invoice(
      session,
      company,
      user.id,
      status="sent",
      invoice_number="F-2",
      invoice_date=date(2026, 9, 10),
      credited_invoice_id=original,
      journal_entry_id=verifikat,
      remaining_amount=0,
      **{key: -value for key, value in amounts.items()},
    )
    row = await select_one(session, "SELECT * FROM invoices WHERE id = CAST(:i AS uuid)", {"i": str(note_id)})
    assert row is not None
    return {**row, "customer": {"name": "Kund AB"}}

  async def refund(self, session: AsyncSession, company: UUID, user: User, note: dict[str, Any], **params: Any) -> RefundRecorded | RefundRefusal:
    base: dict[str, Any] = {"refund_date": "2026-10-20", "settlement_account_number": "1930"}
    return await refund_credit_note(session, company, user.id, credit_note=note, **{**base, **params})

  async def on_1510(self, session: AsyncSession, company: UUID) -> Decimal:
    return (
      await session.execute(
        text("""
          SELECT sum(l.debit_amount - l.credit_amount) FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
           WHERE je.company_id = :c AND je.status = 'posted' AND l.account_number = '1510'
        """),
        {"c": company},
      )
    ).scalar_one()

  async def test_pays_1000_back_and_records_999_75_settled(self, session: AsyncSession, company: UUID, user: User, note: dict[str, Any]) -> None:
    result = await self.refund(session, company, user, note)
    assert isinstance(result, RefundRecorded), result
    assert (result.amount, result.paid_amount, result.owed_after, result.refunded_at) == (1000, D("-999.75"), 0, "2026-10-20T12:00:00Z")
    assert await self.on_1510(session, company) == 0
    # A second refund planned from the same read loses the race, and its voucher is cancelled.
    raced = await self.refund(session, company, user, note, force=True)
    assert raced == RefundRefusal("CREDIT_NOTE_REFUND_RACE")
    assert await self.on_1510(session, company) == 0
    count = await session.execute(text("SELECT count(*) FROM invoice_payments WHERE invoice_id = CAST(:i AS uuid)"), {"i": note["id"]})
    assert count.scalar_one() == 1

  async def test_refuses_rows_at_the_reskontras_figure_and_books_nothing_on_a_dry_run(
    self, session: AsyncSession, company: UUID, user: User, note: dict[str, Any]
  ) -> None:
    lines = rows(("1510", D("999.75"), D(0)), ("1930", D(0), D("999.75")))
    assert await self.refund(session, company, user, note, custom_lines=lines) == RefundRefusal(
      "CREDIT_NOTE_REFUND_ORE_LEFT", {"owed": D(1000), "amount": D("999.75")}
    )
    dry = await self.refund(session, company, user, note, dry_run=True)
    assert isinstance(dry, RefundRecorded)
    assert (dry.dry_run, dry.amount, dry.journal_entry_id) == (True, 1000, None)
    assert await self.on_1510(session, company) == -1000

  async def test_warns_when_a_verifikat_booked_by_hand_already_paid_it_back(
    self, session: AsyncSession, company: UUID, user: User, note: dict[str, Any]
  ) -> None:
    period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
    by_hand = await insert_posted_journal_entry(
      session,
      Seeded(user.id, company, period),
      voucher_number=2,
      entry_date=date(2026, 9, 15),
      source_type="manual",
      lines=(Line("1510", debit_amount=D(1000)), Line("1930", credit_amount=D(1000))),
    )
    refusal = await self.refund(session, company, user, note)
    assert isinstance(refusal, RefundRefusal)
    assert (refusal.code, [c["journal_entry_id"] for c in (refusal.details or {})["candidates"]]) == ("CREDIT_NOTE_REFUND_LIKELY_BOOKED", [str(by_hand)])
    assert isinstance(await self.refund(session, company, user, note, force=True), RefundRecorded)
