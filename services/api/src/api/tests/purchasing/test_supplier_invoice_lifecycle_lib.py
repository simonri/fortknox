"""Port of src/lib/supplier-invoices/__tests__/lifecycle.test.ts (37) and stages.test.ts (22, the chip words case on the web
copy): the app-side overdue
predicate, the attest and bank-entered guards, the verifikat field lock (#1230) and the derived lifecycle stage.

The overdue assertions mirror update_overdue_supplier_invoices(); the pg-real test pins the SQL side, this file the app
side, so the two cannot drift apart silently.
"""

from itertools import product
from typing import Any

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
from api.supplier_invoices.lifecycle_stages import (
  SUPPLIER_INVOICE_STAGES,
  bank_entered_holds,
  count_by_stage,
  derive_stage,
  has_open_bank_payment_order,
  open_payment_marker,
  stage_index,
  stages_for,
)
from api.transactions.payments.order_status import PAYMENT_ORDER_STATUSES, payment_order_waits_for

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

BASE: Any = {"status": "registered", "approved_at": None, "is_credit_note": False, "in_open_batch": False, "reconciled": False}
# A company with an attest step: faktureringsmetoden with the attest policy on.
ATTESTING: Any = {**BASE, "accounting_method": "accrual", "attest_policy_on": True}
ATTESTED: tuple[dict[str, Any], ...] = ({"approved_at": "2026-09-06T10:00:00Z"}, {"status": "approved"}, {"status": "overdue", "approved_at": "x"})
WITHOUT_ATTEST = ("incoming", "registered", "in_file", "paid", "reconciled")
BATCH = {"id": "batch-1", "created_at": "2026-10-01T08:00:00Z"}


def order_in(status: str) -> dict[str, Any]:
  return {"id": "order-1", "status": status, "created_at": "2026-10-15T13:54:35Z", "provider_status": None, "provider_error_code": None}


def covered(status: str, *, batch: Any = None, order: Any = None, **extra: Any) -> dict[str, Any]:
  return {"status": status, "open_payment": {"batch": batch, "payment_order": order}, **extra}


class TestSupplierInvoiceStages:
  def test_walks_the_ladder_from_registered_to_reconciled(self) -> None:
    assert derive_stage(ATTESTING) == "registered"
    assert derive_stage({**ATTESTING, "status": "overdue"}) == "registered"
    assert derive_stage({**ATTESTING, "approved_at": "2026-09-06T10:00:00Z"}) == "approved"
    assert derive_stage({**ATTESTING, "status": "approved"}) == "approved"
    assert derive_stage({**ATTESTING, "approved_at": "2026-09-06T10:00:00Z", "in_open_batch": True}) == "in_file"
    assert derive_stage({**ATTESTING, "status": "paid", "approved_at": "2026-09-06T10:00:00Z"}) == "paid"
    assert derive_stage({**ATTESTING, "status": "paid", "reconciled": True}) == "reconciled"

  def test_takes_credit_notes_and_credited_invoices_off_the_ladder(self) -> None:
    assert derive_stage({**BASE, "is_credit_note": True}) == "credited"
    assert derive_stage({**BASE, "status": "credited"}) == "credited"
    assert derive_stage({**BASE, "status": "reversed", "approved_at": "x"}) == "credited"
    assert stage_index("credited") == -1

  def test_a_paid_invoice_still_in_an_old_batch_reads_as_paid_not_in_file(self) -> None:
    assert derive_stage({**BASE, "status": "paid", "in_open_batch": True}) == "paid"

  def test_only_faktureringsmetoden_with_the_attest_policy_on_has_the_attest_step(self) -> None:
    assert stages_for("cash", True) == WITHOUT_ATTEST
    assert stages_for("cash", False) == WITHOUT_ATTEST
    assert stages_for("accrual", True) == SUPPLIER_INVOICE_STAGES
    assert stages_for(None, True) == SUPPLIER_INVOICE_STAGES
    assert stages_for("accrual", False) == WITHOUT_ATTEST
    assert stages_for("accrual", None) == WITHOUT_ATTEST

  def test_keeps_an_attested_kontantmetod_invoice_on_its_own_ladder(self) -> None:
    cash = {**BASE, "accounting_method": "cash", "attest_policy_on": True}
    for attested in ATTESTED:
      assert derive_stage({**cash, **attested}) == "registered"
    # The later steps are the same on both ladders.
    assert derive_stage({**cash, "status": "approved", "in_open_batch": True}) == "in_file"
    assert derive_stage({**cash, "status": "paid", "approved_at": "x", "reconciled": True}) == "reconciled"
    # Faktureringsmetoden with the policy on, and a caller that does not say the method, still attest.
    assert derive_stage({**ATTESTING, "status": "approved"}) == "approved"
    assert derive_stage({**ATTESTING, "accounting_method": None, "status": "approved"}) == "approved"

  def test_keeps_an_attested_invoice_of_a_company_without_an_attest_policy_on_its_own_ladder(self) -> None:
    no_policy = {**BASE, "accounting_method": "accrual", "attest_policy_on": False}
    for attested in ATTESTED:
      assert derive_stage({**no_policy, **attested}) == "registered"
    assert derive_stage({**no_policy, "in_open_batch": True}) == "in_file"
    assert derive_stage({**BASE, "accounting_method": "accrual", "status": "approved"}) == "registered"

  def test_always_answers_a_step_on_the_company_ladder(self) -> None:
    statuses = ("registered", "approved", "overdue", "partially_paid", "disputed", "paid")
    for method, policy_on, status, approved_at, in_batch in product(("cash", "accrual"), (True, False), statuses, (None, "x"), (False, True)):
      facts = {"accounting_method": method, "attest_policy_on": policy_on, "status": status, "approved_at": approved_at, "in_open_batch": in_batch}
      assert derive_stage({**BASE, **facts}) in stages_for(method, policy_on)

  def test_counts_invoices_per_stage(self) -> None:
    empty = {"approved_at": None, "batch": None, "payment_order": None, "paid": None, "reconciled_through": None}
    lifecycles: Any = [{"stage": "registered", **empty}, {"stage": "registered", **empty}, {"stage": "paid", **empty}]
    counts = count_by_stage(lifecycles)
    assert counts["registered"] == 2
    assert counts["paid"] == 1
    assert counts["reconciled"] == 0


class TestOpenPaymentMarker:
  """crm#1243"""

  def test_marks_an_unsettled_invoice_a_bank_payment_covers_before_a_file(self) -> None:
    order = order_in("accepted")
    assert open_payment_marker(covered("registered", order=order)) == "bank_payment"
    assert open_payment_marker(covered("overdue", batch=BATCH, order=order)) == "bank_payment"
    assert open_payment_marker(covered("approved", batch=BATCH)) == "payment_file"
    assert open_payment_marker(covered("partially_paid", batch=BATCH)) == "payment_file"

  def test_says_nothing_when_nothing_covers_the_invoice(self) -> None:
    assert open_payment_marker({"status": "registered"}) is None
    assert open_payment_marker({"status": "registered", "open_payment": None}) is None
    assert open_payment_marker(covered("approved")) is None

  def test_says_nothing_on_a_settled_invoice_or_a_credit_note_whatever_still_points_at_it(self) -> None:
    for status in ("paid", "credited", "reversed"):
      assert open_payment_marker(covered(status, batch=BATCH, order=order_in("accepted"))) is None
    assert open_payment_marker(covered("registered", batch=BATCH, order=order_in("accepted"), is_credit_note=True)) is None


class TestABankPaymentThatWaitsForAPersonIsAMarkerOfItsOwn:
  """crm#1925"""

  def test_reads_an_order_nobody_has_approved_or_signed_as_unsigned(self) -> None:
    assert open_payment_marker(covered("approved", order=order_in("draft"))) == "bank_payment_unsigned"
    assert open_payment_marker(covered("approved", order=order_in("approved"))) == "bank_payment_unsigned"

  def test_reads_an_order_that_has_gone_to_the_bank_as_in_payment(self) -> None:
    for status in ("submitted", "awaiting_signature", "awaiting_second_signer", "accepted", "executed"):
      assert open_payment_marker(covered("approved", order=order_in(status))) == "bank_payment"

  def test_unsigned_exactly_when_the_order_waits_for_a_person_for_every_status(self) -> None:
    for status in PAYMENT_ORDER_STATUSES:
      unsigned = open_payment_marker(covered("approved", order=order_in(status))) == "bank_payment_unsigned"
      assert unsigned == (payment_order_waits_for({"status": status}) is not None)

  def test_still_wins_over_a_tick_and_a_file_and_says_nothing_on_a_settled_invoice(self) -> None:
    ticked = covered("approved", batch=BATCH, order=order_in("draft"), **TICK)
    assert open_payment_marker(ticked, "2026-11-12") == "bank_payment_unsigned"
    assert open_payment_marker(covered("paid", order=order_in("draft"))) is None

  def test_counts_as_an_open_bank_payment_order_either_way(self) -> None:
    assert has_open_bank_payment_order("bank_payment") is True
    assert has_open_bank_payment_order("bank_payment_unsigned") is True
    assert has_open_bank_payment_order("bank_entered") is False
    assert has_open_bank_payment_order("payment_file") is False
    assert has_open_bank_payment_order(None) is False


# 12 500 kr due 30 Nov, ticked on 10 Nov.
TICK: dict[str, Any] = {"bank_entered_at": "2026-11-10T09:00:00Z", "due_date": "2026-11-30", "remaining_amount": 12500}
TICKED: dict[str, Any] = {"status": "approved", **TICK}
TICK_TODAY = "2026-11-12"


class TestTheInlagdIBankenTickAsAPaymentUnderWay:
  """crm#1824"""

  def test_marks_a_ticked_invoice_that_has_not_fallen_due_the_due_date_itself_included(self) -> None:
    assert open_payment_marker(TICKED, TICK_TODAY) == "bank_entered"
    assert open_payment_marker({**TICKED, "due_date": TICK_TODAY}, TICK_TODAY) == "bank_entered"
    assert open_payment_marker({**TICKED, "status": "partially_paid", "remaining_amount": 2500}, TICK_TODAY) == "bank_entered"
    assert open_payment_marker({**TICKED, "status": "registered"}, TICK_TODAY) == "bank_entered"

  def test_lets_go_of_the_tick_once_the_invoice_has_fallen_due_and_is_still_unpaid(self) -> None:
    # The day after the due date, before the nightly flip has stored 'overdue'.
    assert open_payment_marker({**TICKED, "due_date": "2026-11-11"}, TICK_TODAY) is None
    assert open_payment_marker({**TICKED, "status": "overdue", "due_date": "2026-11-01"}, TICK_TODAY) is None
    # A part-paid invoice is never flipped to 'overdue': the date decides.
    assert open_payment_marker({**TICKED, "status": "partially_paid", "remaining_amount": 2500, "due_date": "2026-11-01"}, TICK_TODAY) is None
    # A file under the lapsed tick is what is left to say.
    assert open_payment_marker(covered("approved", batch=BATCH, **{**TICK, "due_date": "2026-11-01"}), TICK_TODAY) == "payment_file"

  def test_reads_a_real_bank_payment_order_before_the_tick_and_the_tick_before_a_file(self) -> None:
    order = order_in("accepted")
    assert open_payment_marker(covered("approved", order=order, **TICK), TICK_TODAY) == "bank_payment"
    # The order holds past the due date; the tick does not.
    assert open_payment_marker(covered("overdue", order=order, **{**TICK, "due_date": "2026-11-01"}), TICK_TODAY) == "bank_payment"
    assert open_payment_marker(covered("approved", batch=BATCH, **TICK), TICK_TODAY) == "bank_entered"

  def test_says_nothing_once_the_tick_is_taken_back_on_a_settled_invoice_or_on_a_credit_note(self) -> None:
    assert open_payment_marker({**TICKED, "bank_entered_at": None}, TICK_TODAY) is None
    assert open_payment_marker({**TICKED, "status": "paid", "remaining_amount": 0}, TICK_TODAY) is None
    assert open_payment_marker({**TICKED, "is_credit_note": True}, TICK_TODAY) is None

  def test_answers_the_same_question_for_the_to_pay_counts(self) -> None:
    assert bank_entered_holds(TICKED, TICK_TODAY) is True
    assert bank_entered_holds({**TICKED, "due_date": "2026-11-11"}, TICK_TODAY) is False
    assert bank_entered_holds({**TICKED, "bank_entered_at": None}, TICK_TODAY) is False
    # Nothing left to pay is not a debt that has fallen due.
    assert bank_entered_holds({**TICKED, "due_date": "2026-11-01", "remaining_amount": 0.004}, TICK_TODAY) is True
    # A reader that did not fetch the due date or the amount: the stored status decides.
    bare = {"status": "approved", "bank_entered_at": TICK["bank_entered_at"]}
    assert bank_entered_holds(bare, TICK_TODAY) is True
    assert bank_entered_holds({**bare, "due_date": "2026-11-01"}, TICK_TODAY) is False
    assert bank_entered_holds({**bare, "status": "overdue"}, TICK_TODAY) is False
