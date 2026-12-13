"""Port of src/lib/bookkeeping/__tests__/booking-mode.test.ts (51 cases)."""

import importlib
from typing import Any

import pytest
from api.bookkeeping.booking_mode import (
  books_invoices_on_issue,
  cash_partial_block_reason,
  credit_note_needs_journal_entry,
  invoice_booking_moment,
  supplier_credit_note_needs_journal_entry,
)
from api.tests.port_manifest import behind_pin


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


# booking-mode.ts at f55bc8614 is bookkeeping.delta.18: the describes it added read their functions off the module and
# are behind the pin until that chunk ports them.
BOOKING_MODE_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-mode.ts", "the f55bc8614 booking-mode functions")


def _mode(name: str) -> Any:
  return getattr(importlib.import_module("api.bookkeeping.booking_mode"), name)


_ACCRUAL = {"accounting_method": "accrual", "defer_invoice_booking": False}


@BOOKING_MODE_HEAD
class TestIssueBooksDocument:
  # crm#1202
  def test_books_a_faktura_at_issue_exactly_when_the_company_books_invoices_on_issue(self) -> None:
    issue_books_document = _mode("issue_books_document")
    assert issue_books_document({"document_type": "invoice"}, _ACCRUAL) is True
    assert issue_books_document({"document_type": None}, _ACCRUAL) is True
    assert issue_books_document({}, None) is True
    assert issue_books_document({"document_type": "invoice"}, {"accounting_method": "cash"}) is False
    assert issue_books_document({"document_type": "invoice"}, {"accounting_method": "accrual", "defer_invoice_booking": True}) is False

  @pytest.mark.parametrize("document_type", ["quote", "proforma", "delivery_note"])
  def test_never_books_a_non_invoice_even_under_faktureringsmetoden(self, document_type: str) -> None:
    issue_books_document = _mode("issue_books_document")
    assert issue_books_document({"document_type": document_type}, _ACCRUAL) is False
    assert issue_books_document({"document_type": document_type}, None) is False


# ML 2023:200 7 kap. 26 and 40 §§: the moms of an EU goods acquisition belongs to the period the invoice is issued in,
# whatever the buyer's method; 7 kap. 16 § lets reverse charge wait for the payment only for services from abroad and
# domestic reverse charge (16 kap. 6, 8-16 §§), not 16 kap. 17 §.
_EU_GOODS = {"reverse_charge": True, "reverse_charge_kind": "eu_goods"}
_EU_SERVICES = {"reverse_charge": True, "reverse_charge_kind": "eu_services"}


@BOOKING_MODE_HEAD
class TestSupplierInvoiceBookingMoment:
  # #73
  def test_books_an_eu_goods_acquisition_at_registration_under_kontantmetoden(self) -> None:
    moment, on_registration = _mode("supplier_invoice_booking_moment"), _mode("supplier_invoice_books_on_registration")
    assert moment("payment", _EU_GOODS, "eu_business") == "issue"
    assert on_registration({"accounting_method": "cash"}, _EU_GOODS, "eu_business") is True
    # The defer flag never wins under kontantmetoden (invoiceBookingMoment), here neither.
    assert on_registration({"accounting_method": "cash", "defer_invoice_booking": True}, _EU_GOODS, "eu_business") is True

  def test_keeps_every_other_kontantmetoden_supplier_invoice_at_payment(self) -> None:
    on_registration = _mode("supplier_invoice_books_on_registration")
    cash = {"accounting_method": "cash"}
    # EU services (16 kap. 9 §) and services from outside the EU follow 7 kap. 16 §.
    assert on_registration(cash, _EU_SERVICES, "eu_business") is False
    assert on_registration(cash, {"reverse_charge": True, "reverse_charge_kind": None}, "eu_business") is False
    assert on_registration(cash, {"reverse_charge": True}, "non_eu_business") is False
    # Domestic reverse charge (byggtjänster, 16 kap. 13 §) and plain domestic purchases.
    assert on_registration(cash, {"reverse_charge": True}, "swedish_business") is False
    assert on_registration(cash, {"reverse_charge": False}, "swedish_business") is False
    # The goods word means nothing without reverse charge or from a supplier outside the EU.
    assert on_registration(cash, {**_EU_GOODS, "reverse_charge": False}, "eu_business") is False
    assert on_registration(cash, _EU_GOODS, "swedish_business") is False
    assert on_registration(cash, _EU_GOODS, "non_eu_business") is False

  def test_leaves_faktureringsmetoden_and_deferred_booking_as_they_were(self) -> None:
    moment, on_registration = _mode("supplier_invoice_booking_moment"), _mode("supplier_invoice_books_on_registration")
    assert moment("issue", _EU_SERVICES, "eu_business") == "issue"
    assert moment("manual", _EU_GOODS, "eu_business") == "manual"
    assert on_registration({"accounting_method": "accrual"}, _EU_GOODS, "eu_business") is True
    assert on_registration({"accounting_method": "accrual"}, {"reverse_charge": False}, "swedish_business") is True
    assert on_registration({"accounting_method": "accrual", "defer_invoice_booking": True}, _EU_GOODS, "eu_business") is False
    assert on_registration(None, _EU_GOODS, "eu_business") is True


# ML 2023:200 7 kap. 26 §: the output moms of an EU goods acquisition is reported for the invoice's period, but at the
# latest for the period holding the 15th of the month after the month of the acquisition (7 kap. 12 §); 7 kap. 40 §
# deducts the input moms in the same period.
@BOOKING_MODE_HEAD
class TestSupplierInvoiceRegistrationDate:
  # #93
  def test_dates_a_late_eu_goods_invoice_on_the_15th_of_the_month_after_delivery(self) -> None:
    registration_date = _mode("supplier_invoice_registration_date")
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-03-05", "delivery_date": "2026-01-10"}, "eu_business") == "2026-02-15"
    # December delivery: the cap is in January of the next year.
    assert registration_date({**_EU_GOODS, "invoice_date": "2027-01-20", "delivery_date": "2026-12-31"}, "eu_business") == "2027-01-15"

  def test_keeps_the_invoice_date_when_the_invoice_came_on_time_or_before_the_delivery(self) -> None:
    registration_date = _mode("supplier_invoice_registration_date")
    # Issued on the 15th itself, before it, and before the goods arrived.
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-02-15", "delivery_date": "2026-01-10"}, "eu_business") == "2026-02-15"
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-01-31", "delivery_date": "2026-01-10"}, "eu_business") == "2026-01-31"
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-01-05", "delivery_date": "2026-02-20"}, "eu_business") == "2026-01-05"

  def test_keeps_the_invoice_date_without_a_delivery_date_or_for_anything_but_an_eu_goods_acquisition(self) -> None:
    registration_date = _mode("supplier_invoice_registration_date")
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-03-05"}, "eu_business") == "2026-03-05"
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-03-05", "delivery_date": None}, "eu_business") == "2026-03-05"
    late = {"invoice_date": "2026-03-05", "delivery_date": "2026-01-10"}
    # EU services, services from outside the EU, domestic purchases.
    assert registration_date({**late, "reverse_charge": True, "reverse_charge_kind": "eu_services"}, "eu_business") == "2026-03-05"
    assert registration_date({**late, "reverse_charge": True}, "eu_business") == "2026-03-05"
    assert registration_date({**late, **_EU_GOODS}, "non_eu_business") == "2026-03-05"
    assert registration_date({**late, "reverse_charge": False}, "swedish_business") == "2026-03-05"
    assert registration_date({**late, **_EU_GOODS, "reverse_charge": False}, "eu_business") == "2026-03-05"

  def test_ignores_a_delivery_date_it_cannot_read(self) -> None:
    registration_date = _mode("supplier_invoice_registration_date")
    assert registration_date({**_EU_GOODS, "invoice_date": "2026-03-05", "delivery_date": "januari"}, "eu_business") == "2026-03-05"


@BOOKING_MODE_HEAD
class TestCashProRataUnsupportedReason:
  def test_accepts_a_sek_invoice_without_a_tax_deduction(self) -> None:
    reason = _mode("cash_pro_rata_unsupported_reason")
    assert reason({"currency": "SEK", "deduction_total": 0, "items": [{"deduction_type": None}]}) is None
    assert reason({"currency": "SEK"}) is None

  def test_treats_a_missing_currency_as_sek(self) -> None:
    assert _mode("cash_pro_rata_unsupported_reason")({"currency": None}) is None

  def test_refuses_a_foreign_currency_invoice(self) -> None:
    assert _mode("cash_pro_rata_unsupported_reason")({"currency": "EUR"}) == "foreign_currency"

  def test_refuses_a_deduction_on_the_header_or_on_any_item(self) -> None:
    reason = _mode("cash_pro_rata_unsupported_reason")
    assert reason({"currency": "SEK", "deduction_total": 7500}) == "tax_deduction"
    assert reason({"currency": "SEK", "items": [{"deduction_type": None}, {"deduction_type": "rut"}]}) == "tax_deduction"

  def test_ignores_float_noise_below_half_an_ore_on_the_header_deduction(self) -> None:
    assert _mode("cash_pro_rata_unsupported_reason")({"currency": "SEK", "deduction_total": 0.001}) is None


_DEFERRED = {"accounting_method": "accrual", "defer_invoice_booking": True}
_UNBOOKED = {"status": "sent", "journal_entry_id": None, "paid_at": None, "paid_amount": 0}


class TestCreditBooksOriginalFirst:
  # accounted#45
  @BOOKING_MODE_HEAD
  def test_books_a_sent_or_overdue_deferred_original_that_has_no_verifikat_first(self) -> None:
    first = _mode("credit_books_original_first")
    assert first(_DEFERRED, _UNBOOKED) is True
    assert first(_DEFERRED, {**_UNBOOKED, "status": "overdue"}) is True

  @BOOKING_MODE_HEAD
  def test_leaves_an_original_that_reached_the_ledger_alone_linked_or_booked_by_its_payment(self) -> None:
    first = _mode("credit_books_original_first")
    assert first(_DEFERRED, {**_UNBOOKED, "journal_entry_id": "je-1"}) is False
    assert first(_DEFERRED, {**_UNBOOKED, "status": "paid"}) is False
    assert first(_DEFERRED, {**_UNBOOKED, "paid_at": "2026-10-01T10:00:00Z"}) is False
    assert first(_DEFERRED, {**_UNBOOKED, "paid_amount": 100}) is False

  @BOOKING_MODE_HEAD
  def test_never_books_first_where_the_company_books_at_issue_an_unlinked_original_there_was_migrated_or_imported_booked(self) -> None:
    first = _mode("credit_books_original_first")
    assert first({"accounting_method": "accrual", "defer_invoice_booking": False}, _UNBOOKED) is False
    assert first({"accounting_method": "accrual"}, _UNBOOKED) is False
    assert first(None, _UNBOOKED) is False

  @BOOKING_MODE_HEAD
  def test_never_books_first_under_kontantmetoden_defer_flag_or_not(self) -> None:
    first = _mode("credit_books_original_first")
    assert first({"accounting_method": "cash", "defer_invoice_booking": True}, _UNBOOKED) is False
    assert first({"accounting_method": "cash"}, _UNBOOKED) is False

  @BOOKING_MODE_HEAD
  def test_needs_an_original_to_read(self) -> None:
    assert _mode("credit_books_original_first")(_DEFERRED, None) is False

  def test_still_has_the_credit_post_its_own_verifikat_after_the_original_is_booked(self) -> None:
    assert credit_note_needs_journal_entry("accrual", _UNBOOKED) is True


_SUPPLIER_UNBOOKED = {"registration_journal_entry_id": None, "payment_journal_entry_id": None, "status": "approved", "paid_at": None, "paid_amount": 0}


class TestSupplierCreditBooksOriginalFirst:
  # accounted#58
  @BOOKING_MODE_HEAD
  def test_books_a_registered_approved_or_overdue_deferred_original_that_has_no_verifikat_first(self) -> None:
    first = _mode("supplier_credit_books_original_first")
    assert first(_DEFERRED, _SUPPLIER_UNBOOKED) is True
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "status": "registered"}) is True
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "status": "overdue"}) is True

  @BOOKING_MODE_HEAD
  def test_leaves_an_original_that_reached_the_ledger_alone_linked_or_reached_by_a_payment(self) -> None:
    first = _mode("supplier_credit_books_original_first")
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "registration_journal_entry_id": "je-1"}) is False
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "payment_journal_entry_id": "je-2"}) is False
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "status": "paid"}) is False
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "paid_at": "2026-10-01T10:00:00Z"}) is False
    assert first(_DEFERRED, {**_SUPPLIER_UNBOOKED, "paid_amount": 100}) is False

  @BOOKING_MODE_HEAD
  def test_never_books_first_where_the_company_books_at_registration_an_unlinked_original_there_was_migrated_or_imported_booked(
    self,
  ) -> None:
    first = _mode("supplier_credit_books_original_first")
    assert first({"accounting_method": "accrual", "defer_invoice_booking": False}, _SUPPLIER_UNBOOKED) is False
    assert first({"accounting_method": "accrual"}, _SUPPLIER_UNBOOKED) is False
    assert first(None, _SUPPLIER_UNBOOKED) is False

  @BOOKING_MODE_HEAD
  def test_never_books_first_under_kontantmetoden_defer_flag_or_not(self) -> None:
    first = _mode("supplier_credit_books_original_first")
    assert first({"accounting_method": "cash", "defer_invoice_booking": True}, _SUPPLIER_UNBOOKED) is False
    assert first({"accounting_method": "cash"}, _SUPPLIER_UNBOOKED) is False
    # ...where an unpaid original's credit posts nothing at all.
    assert supplier_credit_note_needs_journal_entry("cash", _SUPPLIER_UNBOOKED) is False

  @BOOKING_MODE_HEAD
  def test_needs_an_original_to_read(self) -> None:
    assert _mode("supplier_credit_books_original_first")(_DEFERRED, None) is False

  def test_still_has_the_credit_post_its_own_verifikat_after_the_original_is_booked(self) -> None:
    assert supplier_credit_note_needs_journal_entry("accrual", _SUPPLIER_UNBOOKED) is True
