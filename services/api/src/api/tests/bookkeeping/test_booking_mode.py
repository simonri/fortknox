"""Port of src/lib/bookkeeping/__tests__/booking-mode.test.ts (25 cases)."""

from typing import Any

from api.bookkeeping.booking_mode import (
  books_invoices_on_issue,
  cash_partial_block_reason,
  credit_note_needs_journal_entry,
  invoice_booking_moment,
  supplier_credit_note_needs_journal_entry,
)


class TestBooksInvoicesOnIssue:
  def test_books_at_issue_for_accrual_companies_by_default(self) -> None:
    assert books_invoices_on_issue({"accounting_method": "accrual"}) is True
    assert books_invoices_on_issue({"accounting_method": "accrual", "defer_invoice_booking": False}) is True

  def test_defers_when_defer_invoice_booking_is_on(self) -> None:
    assert books_invoices_on_issue({"accounting_method": "accrual", "defer_invoice_booking": True}) is False

  def test_never_books_at_issue_under_the_cash_method_regardless_of_the_flag(self) -> None:
    assert books_invoices_on_issue({"accounting_method": "cash"}) is False
    assert books_invoices_on_issue({"accounting_method": "cash", "defer_invoice_booking": True}) is False

  def test_treats_missing_settings_as_the_historical_accrual_default(self) -> None:
    assert books_invoices_on_issue(None) is True
    assert books_invoices_on_issue({}) is True


class TestInvoiceBookingMoment:
  def test_books_at_issue_under_faktureringsmetoden_and_while_settings_are_missing(self) -> None:
    assert invoice_booking_moment({"accounting_method": "accrual"}) == "issue"
    assert invoice_booking_moment(None) == "issue"
    assert invoice_booking_moment({}) == "issue"

  def test_books_at_payment_under_kontantmetoden_whatever_the_defer_flag_says(self) -> None:
    assert invoice_booking_moment({"accounting_method": "cash"}) == "payment"
    assert invoice_booking_moment({"accounting_method": "cash", "defer_invoice_booking": True}) == "payment"

  def test_books_at_the_explicit_bokfor_step_when_booking_is_deferred(self) -> None:
    assert invoice_booking_moment({"accounting_method": "accrual", "defer_invoice_booking": True}) == "manual"


_BASE: dict[str, Any] = {
  "invoice_already_booked": False,
  "accounting_method": "cash",
  "prior_paid_amount": 0,
  "pays_remaining_in_full": True,
}


def _block(**overrides: Any) -> Any:
  return cash_partial_block_reason(**{**_BASE, **overrides})


class TestCashPartialBlockReason:
  def test_allows_a_full_settlement_from_a_fully_unpaid_state(self) -> None:
    assert _block() is None

  def test_blocks_a_partial_payment_on_a_never_booked_cash_invoice(self) -> None:
    assert _block(pays_remaining_in_full=False) == "partial_payment"

  def test_blocks_completing_a_previously_part_paid_never_booked_invoice(self) -> None:
    assert _block(prior_paid_amount=500) == "previously_partially_paid"

  def test_never_blocks_invoices_that_were_booked_at_issue(self) -> None:
    assert _block(invoice_already_booked=True, pays_remaining_in_full=False) is None

  def test_never_blocks_under_the_accrual_method_including_the_null_settings_fallback(self) -> None:
    assert _block(accounting_method="accrual", pays_remaining_in_full=False) is None
    assert _block(accounting_method="", pays_remaining_in_full=False) is None

  def test_ignores_sub_ore_noise_in_the_prior_paid_amount(self) -> None:
    assert _block(prior_paid_amount=0.004) is None
    assert _block(prior_paid_amount=None) is None


_UNPAID_CUSTOMER: dict[str, Any] = {"journal_entry_id": None, "status": "sent", "paid_at": None, "paid_amount": 0}


class TestCreditNoteNeedsJournalEntry:
  def test_always_reverses_under_faktureringsmetoden_even_for_an_unpaid_original(self) -> None:
    assert credit_note_needs_journal_entry("accrual", _UNPAID_CUSTOMER) is True
    # Empty/absent accounting_method falls back to accrual, like the rest of the module.
    assert credit_note_needs_journal_entry("", _UNPAID_CUSTOMER) is True

  def test_skips_under_kontantmetoden_while_the_original_is_still_unpaid(self) -> None:
    assert credit_note_needs_journal_entry("cash", _UNPAID_CUSTOMER) is False

  def test_reverses_under_kontantmetoden_once_the_payment_booked_the_sale(self) -> None:
    paid = {**_UNPAID_CUSTOMER, "status": "paid", "paid_at": "2026-03-12", "paid_amount": 12500, "journal_entry_id": "je-1"}
    assert credit_note_needs_journal_entry("cash", paid) is True

  def test_reverses_on_any_single_booked_ness_signal_in_isolation(self) -> None:
    assert credit_note_needs_journal_entry("cash", {**_UNPAID_CUSTOMER, "journal_entry_id": "je-1"}) is True
    assert credit_note_needs_journal_entry("cash", {**_UNPAID_CUSTOMER, "status": "paid"}) is True
    assert credit_note_needs_journal_entry("cash", {**_UNPAID_CUSTOMER, "paid_at": "2026-03-12"}) is True
    assert credit_note_needs_journal_entry("cash", {**_UNPAID_CUSTOMER, "paid_amount": 12500}) is True

  def test_catches_a_part_paid_original_whose_payment_already_booked_the_sale(self) -> None:
    part_paid = {**_UNPAID_CUSTOMER, "status": "partially_paid", "paid_amount": 5000, "journal_entry_id": "je-2"}
    assert credit_note_needs_journal_entry("cash", part_paid) is True

  def test_ignores_sub_ore_noise_and_missing_rows(self) -> None:
    assert credit_note_needs_journal_entry("cash", {**_UNPAID_CUSTOMER, "paid_amount": 0.004}) is False
    assert credit_note_needs_journal_entry("cash", {**_UNPAID_CUSTOMER, "paid_amount": None}) is False
    assert credit_note_needs_journal_entry("cash", None) is False


_UNPAID_SUPPLIER: dict[str, Any] = {
  "registration_journal_entry_id": None,
  "payment_journal_entry_id": None,
  "status": "registered",
  "paid_at": None,
  "paid_amount": 0,
}


class TestSupplierCreditNoteNeedsJournalEntry:
  def test_always_reverses_under_faktureringsmetoden_even_for_an_unpaid_original(self) -> None:
    assert supplier_credit_note_needs_journal_entry("accrual", _UNPAID_SUPPLIER) is True
    assert supplier_credit_note_needs_journal_entry("", _UNPAID_SUPPLIER) is True

  def test_skips_under_kontantmetoden_while_the_original_is_still_unpaid(self) -> None:
    assert supplier_credit_note_needs_journal_entry("cash", _UNPAID_SUPPLIER) is False

  def test_reverses_under_kontantmetoden_once_the_payment_booked_the_expense(self) -> None:
    paid = {**_UNPAID_SUPPLIER, "status": "paid", "paid_at": "2026-03-12", "paid_amount": 781, "payment_journal_entry_id": "je-1"}
    assert supplier_credit_note_needs_journal_entry("cash", paid) is True

  def test_reverses_on_any_single_booked_ness_signal_in_isolation(self) -> None:
    assert supplier_credit_note_needs_journal_entry("cash", {**_UNPAID_SUPPLIER, "payment_journal_entry_id": "je-1"}) is True
    assert supplier_credit_note_needs_journal_entry("cash", {**_UNPAID_SUPPLIER, "registration_journal_entry_id": "je-2"}) is True
    assert supplier_credit_note_needs_journal_entry("cash", {**_UNPAID_SUPPLIER, "status": "paid"}) is True
    assert supplier_credit_note_needs_journal_entry("cash", {**_UNPAID_SUPPLIER, "paid_at": "2026-03-12"}) is True

  def test_catches_a_part_paid_original_that_predates_the_1413_guard(self) -> None:
    # status is still 'partially_paid', but a payment entry exists, so the expense IS on the ledger.
    part_paid = {**_UNPAID_SUPPLIER, "status": "partially_paid", "paid_amount": 781, "payment_journal_entry_id": "je-3"}
    assert supplier_credit_note_needs_journal_entry("cash", part_paid) is True

  def test_ignores_sub_ore_noise_and_missing_rows(self) -> None:
    assert supplier_credit_note_needs_journal_entry("cash", {**_UNPAID_SUPPLIER, "paid_amount": 0.004}) is False
    assert supplier_credit_note_needs_journal_entry("cash", {**_UNPAID_SUPPLIER, "paid_amount": None}) is False
    assert supplier_credit_note_needs_journal_entry("cash", None) is False
