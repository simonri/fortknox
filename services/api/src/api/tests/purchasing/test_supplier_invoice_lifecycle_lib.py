"""Port of src/lib/supplier-invoices/__tests__/lifecycle.test.ts (37) and stages.test.ts (5): the app-side overdue
predicate, the attest and bank-entered guards, the verifikat field lock (#1230) and the derived lifecycle stage.

The overdue assertions mirror update_overdue_supplier_invoices(); the pg-real test pins the SQL side, this file the app
side, so the two cannot drift apart silently.
"""

import pytest
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.supplier_invoices.lifecycle import (
  can_approve_supplier_invoice,
  can_mark_supplier_invoice_bank_entered,
  can_mark_supplier_invoice_paid,
  company_attests_supplier_invoices,
  find_changed_verifikat_fields,
  find_locked_verifikat_fields,
  is_overdue_payable,
  is_unsettled_supplier_invoice_status,
  payable_supplier_invoice_statuses,
  resolve_unsettled_status,
)
from api.supplier_invoices.lifecycle_stages import SUPPLIER_INVOICE_STAGES, count_by_stage, derive_stage, stage_index, stages_for

TODAY = "2026-07-27"
PAST = "2026-07-01"
FUTURE = "2026-12-31"


class TestIsOverduePayable:
  def test_is_true_for_an_unpaid_payable_past_its_due_date(self) -> None:
    assert is_overdue_payable({"due_date": PAST, "remaining_amount": 1000}, TODAY) is True

  def test_is_false_on_the_due_date_itself(self) -> None:
    assert is_overdue_payable({"due_date": TODAY, "remaining_amount": 1000}, TODAY) is False

  def test_is_false_when_nothing_is_left_to_pay_ore_rounding_included(self) -> None:
    assert is_overdue_payable({"due_date": PAST, "remaining_amount": 0}, TODAY) is False
    assert is_overdue_payable({"due_date": PAST, "remaining_amount": 0.004}, TODAY) is False
    assert is_overdue_payable({"due_date": PAST, "remaining_amount": 0.01}, TODAY) is True

  def test_is_false_for_a_credit_note(self) -> None:
    assert is_overdue_payable({"due_date": PAST, "remaining_amount": 1000, "is_credit_note": True}, TODAY) is False


class TestResolveUnsettledStatus:
  def test_returns_overdue_for_a_past_due_payable_regardless_of_attest_state(self) -> None:
    assert resolve_unsettled_status({"due_date": PAST, "remaining_amount": 1000}, TODAY) == "overdue"
    assert resolve_unsettled_status({"due_date": PAST, "remaining_amount": 1000, "approved_at": "2026-07-02T08:00:00Z"}, TODAY) == "overdue"

  def test_un_flips_to_registered_when_the_due_date_moves_out_of_the_past(self) -> None:
    assert resolve_unsettled_status({"due_date": FUTURE, "remaining_amount": 1000}, TODAY) == "registered"

  def test_un_flips_to_approved_when_the_invoice_was_attested(self) -> None:
    assert resolve_unsettled_status({"due_date": FUTURE, "remaining_amount": 1000, "approved_at": "2026-07-02T08:00:00Z"}, TODAY) == "approved"


class TestIsUnsettledSupplierInvoiceStatus:
  def test_covers_exactly_the_statuses_the_overdue_flip_owns(self) -> None:
    assert is_unsettled_supplier_invoice_status("registered") is True
    assert is_unsettled_supplier_invoice_status("approved") is True
    assert is_unsettled_supplier_invoice_status("overdue") is True
    for settled in ["paid", "partially_paid", "credited", "reversed", "disputed"]:
      assert is_unsettled_supplier_invoice_status(settled) is False


class TestCanApproveSupplierInvoice:
  def test_allows_a_registered_invoice(self) -> None:
    assert can_approve_supplier_invoice({"status": "registered"}) is True

  def test_allows_an_overdue_invoice_that_has_never_been_attested(self) -> None:
    assert can_approve_supplier_invoice({"status": "overdue", "approved_at": None}) is True

  def test_refuses_once_approved_at_is_set_so_approval_is_idempotent(self) -> None:
    assert can_approve_supplier_invoice({"status": "overdue", "approved_at": "2026-07-02T08:00:00Z"}) is False
    assert can_approve_supplier_invoice({"status": "approved", "approved_at": "2026-07-02T08:00:00Z"}) is False

  def test_refuses_settled_statuses(self) -> None:
    assert can_approve_supplier_invoice({"status": "paid"}) is False
    assert can_approve_supplier_invoice({"status": "credited"}) is False


BOOKED = {"registration_journal_entry_id": "je-1", "invoice_date": "2026-06-30", "supplier_invoice_number": "F-1001"}


class TestFindLockedVerifikatFields:
  def test_locks_nothing_while_the_invoice_is_unbooked(self) -> None:
    update = {"invoice_date": "2026-07-15", "supplier_invoice_number": "F-2002"}
    assert find_locked_verifikat_fields(update, {**BOOKED, "registration_journal_entry_id": None}) == []

  def test_locks_the_invoice_date_once_the_registration_entry_is_posted(self) -> None:
    assert find_locked_verifikat_fields({"invoice_date": "2026-07-15"}, BOOKED) == ["invoice_date"]

  def test_locks_the_invoice_number_too(self) -> None:
    assert find_locked_verifikat_fields({"supplier_invoice_number": "F-2002"}, BOOKED) == ["supplier_invoice_number"]

  def test_reports_every_changed_field_so_the_error_can_name_them(self) -> None:
    update = {"invoice_date": "2026-07-15", "supplier_invoice_number": "F-2002"}
    assert find_locked_verifikat_fields(update, BOOKED) == ["invoice_date", "supplier_invoice_number"]

  def test_accepts_a_resent_identical_value(self) -> None:
    update = {"invoice_date": "2026-06-30", "supplier_invoice_number": "F-1001", "due_date": "2026-08-31"}
    assert find_locked_verifikat_fields(update, BOOKED) == []

  def test_leaves_due_date_payment_reference_and_notes_alone(self) -> None:
    assert find_locked_verifikat_fields({"due_date": "2026-09-30", "payment_reference": "OCR-1", "notes": "ny not"}, BOOKED) == []

  def test_treats_a_first_time_value_against_a_null_column_as_a_change(self) -> None:
    assert find_locked_verifikat_fields({"supplier_invoice_number": "F-2002"}, {**BOOKED, "supplier_invoice_number": None}) == ["supplier_invoice_number"]


ROW = {"invoice_date": "2026-06-30", "supplier_invoice_number": "F-1001"}


class TestFindChangedVerifikatFields:
  def test_reports_the_moving_fields_regardless_of_whether_an_entry_is_posted(self) -> None:
    assert find_changed_verifikat_fields({"invoice_date": "2026-07-15"}, ROW) == ["invoice_date"]

  def test_is_empty_when_the_update_only_resends_stored_values(self) -> None:
    assert find_changed_verifikat_fields({**ROW, "notes": "x"}, ROW) == []

  def test_is_empty_for_a_metadata_only_update(self) -> None:
    assert find_changed_verifikat_fields({"due_date": "2026-09-30"}, ROW) == []


class TestCompanyAttestsSupplierInvoices:
  def test_has_no_attest_step_under_kontantmetoden_policy_or_not(self) -> None:
    assert company_attests_supplier_invoices("cash", True) is False
    assert company_attests_supplier_invoices("cash", False) is False

  def test_attests_under_faktureringsmetoden_with_the_policy_on_and_when_the_setting_is_missing(self) -> None:
    assert company_attests_supplier_invoices("accrual", True) is True
    assert company_attests_supplier_invoices(None, True) is True

  def test_has_no_attest_step_under_faktureringsmetoden_without_an_attest_policy_on(self) -> None:
    assert company_attests_supplier_invoices("accrual", False) is False
    # No policy row: off.
    assert company_attests_supplier_invoices("accrual", None) is False
    assert company_attests_supplier_invoices(None, False) is False


SETTLED = ["paid", "credited", "reversed", "disputed"]


class TestCanMarkSupplierInvoicePaid:
  @pytest.mark.parametrize("status", ["approved", "overdue", "partially_paid"])
  def test_offers_an_invoice_under_faktureringsmetoden_policy_or_not(self, status: str) -> None:
    assert can_mark_supplier_invoice_paid({"status": status}, "accrual", True) is True
    assert can_mark_supplier_invoice_paid({"status": status}, "accrual", False) is True

  def test_keeps_a_registered_invoice_behind_attest_under_faktureringsmetoden_with_the_attest_policy_on(self) -> None:
    assert can_mark_supplier_invoice_paid({"status": "registered"}, "accrual", True) is False
    assert can_mark_supplier_invoice_paid({"status": "registered"}, None, True) is False

  def test_offers_a_registered_invoice_under_faktureringsmetoden_without_an_attest_policy(self) -> None:
    assert can_mark_supplier_invoice_paid({"status": "registered"}, "accrual", False) is True
    assert can_mark_supplier_invoice_paid({"status": "registered"}, None, None) is True

  @pytest.mark.parametrize("status", ["registered", "approved", "overdue", "partially_paid"])
  def test_offers_an_invoice_under_kontantmetoden(self, status: str) -> None:
    assert can_mark_supplier_invoice_paid({"status": status}, "cash", True) is True
    assert can_mark_supplier_invoice_paid({"status": status}, "cash", False) is True

  @pytest.mark.parametrize("status", SETTLED)
  def test_never_offers_a_settled_or_disputed_invoice(self, status: str) -> None:
    for policy_on in (True, False):
      assert can_mark_supplier_invoice_paid({"status": status}, "accrual", policy_on) is False
      assert can_mark_supplier_invoice_paid({"status": status}, "cash", policy_on) is False

  def test_agrees_with_company_attests_on_whether_registered_waits_for_attest(self) -> None:
    for method in ("accrual", "cash", None):
      for policy_on in (True, False, None):
        attests = company_attests_supplier_invoices(method, policy_on)
        assert can_mark_supplier_invoice_paid({"status": "registered"}, method, policy_on) is not attests


def test_payable_statuses_add_registered_only_where_the_company_has_no_attest_step() -> None:
  assert payable_supplier_invoice_statuses("accrual", True) == ("approved", "overdue", "partially_paid")
  for method, policy_on in (("accrual", False), ("cash", True), ("cash", False)):
    assert payable_supplier_invoice_statuses(method, policy_on) == ("registered", "approved", "overdue", "partially_paid")


def test_payable_statuses_stay_inside_the_statuses_the_settlement_doors_accept() -> None:
  for method in ("accrual", "cash"):
    for attest_policy_on in (True, False):
      for status in payable_supplier_invoice_statuses(method, attest_policy_on):
        assert status in MATCHABLE_SUPPLIER_INVOICE_STATUSES


class TestCanMarkSupplierInvoiceBankEntered:
  @pytest.mark.parametrize("status", ["approved", "overdue", "partially_paid"])
  def test_allows_a_payable_invoice(self, status: str) -> None:
    assert can_mark_supplier_invoice_bank_entered({"status": status}, "accrual", True) is True
    assert can_mark_supplier_invoice_bank_entered({"status": status}, "accrual", False) is True
    assert can_mark_supplier_invoice_bank_entered({"status": status}, "cash", False) is True

  def test_allows_a_registered_invoice_wherever_the_company_has_no_attest_step(self) -> None:
    assert can_mark_supplier_invoice_bank_entered({"status": "registered"}, "cash", False) is True
    assert can_mark_supplier_invoice_bank_entered({"status": "registered"}, "accrual", False) is True
    assert can_mark_supplier_invoice_bank_entered({"status": "registered"}, "accrual", True) is False

  @pytest.mark.parametrize("status", SETTLED)
  def test_refuses_an_invoice(self, status: str) -> None:
    for method, policy_on in (("accrual", True), ("accrual", False), ("cash", False)):
      assert can_mark_supplier_invoice_bank_entered({"status": status}, method, policy_on) is False

  def test_refuses_a_credit_note_whatever_its_status(self) -> None:
    assert can_mark_supplier_invoice_bank_entered({"status": "approved", "is_credit_note": True}, "accrual", True) is False
    assert can_mark_supplier_invoice_bank_entered({"status": "registered", "is_credit_note": True}, "cash", False) is False
    assert can_mark_supplier_invoice_bank_entered({"status": "registered", "is_credit_note": True}, "accrual", False) is False


# stages.test.ts

BASE = {"status": "registered", "approved_at": None, "is_credit_note": False, "in_open_batch": False, "reconciled": False}


class TestSupplierInvoiceStages:
  def test_walks_the_ladder_from_registered_to_reconciled(self) -> None:
    assert derive_stage(BASE) == "registered"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "status": "overdue"}) == "registered"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "approved_at": "2026-09-06T10:00:00Z"}) == "approved"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "status": "approved"}) == "approved"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "approved_at": "2026-09-06T10:00:00Z", "in_open_batch": True}) == "in_file"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "status": "paid", "approved_at": "2026-09-06T10:00:00Z"}) == "paid"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "status": "paid", "reconciled": True}) == "reconciled"  # type: ignore[arg-type]

  def test_takes_credit_notes_and_credited_invoices_off_the_ladder(self) -> None:
    assert derive_stage({**BASE, "is_credit_note": True}) == "credited"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "status": "credited"}) == "credited"  # type: ignore[arg-type]
    assert derive_stage({**BASE, "status": "reversed", "approved_at": "x"}) == "credited"  # type: ignore[arg-type]
    assert stage_index("credited") == -1

  def test_a_paid_invoice_still_in_an_old_batch_reads_as_paid_not_in_file(self) -> None:
    assert derive_stage({**BASE, "status": "paid", "in_open_batch": True}) == "paid"  # type: ignore[arg-type]

  def test_kontantmetod_companies_skip_the_attest_step(self) -> None:
    assert list(stages_for("cash")) == ["incoming", "registered", "in_file", "paid", "reconciled"]
    assert list(stages_for("accrual")) == list(SUPPLIER_INVOICE_STAGES)
    assert list(stages_for(None)) == list(SUPPLIER_INVOICE_STAGES)

  def test_counts_invoices_per_stage(self) -> None:
    empty = {"approved_at": None, "batch": None, "paid": None, "reconciled_through": None}
    counts = count_by_stage([{"stage": "registered", **empty}, {"stage": "registered", **empty}, {"stage": "paid", **empty}])  # type: ignore[list-item]
    assert counts["registered"] == 2
    assert counts["paid"] == 1
    assert counts["reconciled"] == 0
