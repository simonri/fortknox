"""Port of src/lib/invoices/__tests__/kontantmetod-carried-routing.test.ts (8 cases; the two settleInvoicePayment cases are
TestCarriedInvoiceUnderKontantmetoden in test_settle_invoice_payment.py): routing pins for an invoice carried over a
kontantmetod year end (årsomföring, #3440).

The carry links the invoice to its year_end verifikat through invoices.journal_entry_id or
supplier_invoices.registration_journal_entry_id, and the design rests on every payment door already routing on that link: a
carried invoice is settled against 1510 / 2440 with no revenue, cost or moms, exactly like one booked at issue."""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.booking_mode import credit_note_needs_journal_entry, supplier_credit_note_needs_journal_entry
from api.invoices.apply_supplier_payment import plan_supplier_bank_match
from api.invoices.batch_cash_method_guard import find_cash_method_unbooked_allocations
from api.invoices.invoice_settlement_side import invoice_settlement_side_for
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.invoicing.conftest import insert_draft_entry, insert_invoice, upsert_settings
from sqlalchemy.ext.asyncio import AsyncSession

CARRY = "je-carry-2026"


def plan_carried_supplier_match(amount: int) -> dict[str, Any]:
  return plan_supplier_bank_match(
    {
      "invoice": {
        "total": 500,
        "paid_amount": 0,
        "remaining_amount": 500,
        "currency": "SEK",
        "exchange_rate": None,
        "registration_journal_entry_id": CARRY,
      },
      "transaction": {"amount": amount, "currency": "SEK", "amount_sek": None},
      "accountingMethod": "cash",
    }
  )


class TestPlanSupplierBankMatch:
  def test_plans_a_2440_clearing_not_a_kontantmetod_cash_booking(self) -> None:
    result = plan_carried_supplier_match(-500)
    assert result["ok"] is True
    assert (result["plan"]["booking"]["kind"], result["plan"]["booking"]["sekClearingDebt"]) == ("clearing", 500)

  def test_allows_a_partial_payment_of_a_carried_invoice(self) -> None:
    result = plan_carried_supplier_match(-200)
    assert result["ok"] is True
    assert (result["plan"]["newStatus"], result["plan"]["booking"]["kind"]) == ("partially_paid", "clearing")


class TestFindCashMethodUnbookedAllocations:
  @pytest.mark.asyncio
  async def test_lets_carried_customer_and_supplier_invoices_through_as_pure_clearings(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, accounting_method="cash")
    carry = await insert_draft_entry(session, company, user.id)
    customer_invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="F-1", journal_entry_id=carry)
    supplier_invoice = await insert_supplier_invoice(session, company, user.id, registration_journal_entry_id=carry)
    result = await find_cash_method_unbooked_allocations(
      session,
      company,
      [
        {"kind": "customer_invoice", "invoice_id": str(customer_invoice)},
        {"kind": "supplier_invoice", "supplier_invoice_id": str(supplier_invoice)},
      ],
    )
    assert result == {"ok": True, "unbooked": []}


class TestCreditNotesOnACarriedInvoice:
  def test_reverse_the_carry_customer_the_link_is_the_booked_ness_signal(self) -> None:
    assert credit_note_needs_journal_entry("cash", {"journal_entry_id": CARRY, "status": "sent", "paid_at": None, "paid_amount": 0}) is True

  def test_reverse_the_carry_supplier_the_registration_link_is_the_booked_ness_signal(self) -> None:
    original = {
      "registration_journal_entry_id": CARRY,
      "payment_journal_entry_id": None,
      "status": "registered",
      "paid_at": None,
      "paid_amount": 0,
    }
    assert supplier_credit_note_needs_journal_entry("cash", original) is True


class TestVoucherLinkingSide:
  def test_reads_the_151x_credit_like_an_invoice_booked_at_issue(self) -> None:
    carried = invoice_settlement_side_for("cash", CARRY)
    assert (carried.side, carried.account_prefix) == ("ar_credit", "151")
    never_booked = invoice_settlement_side_for("cash", None)
    assert (never_booked.side, never_booked.account_prefix) == ("bank_debit", "19")
