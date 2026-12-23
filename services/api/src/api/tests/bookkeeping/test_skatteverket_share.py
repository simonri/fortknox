"""Port of src/lib/bookkeeping/__tests__/skatteverket-share.test.ts."""

from decimal import Decimal as D
from typing import Any

from api.bookkeeping.skatteverket_share import (
  live_receivable_outstanding,
  open_skatteverket_share,
  outstanding_less_payouts,
  skatteverket_settled,
  skatteverket_settled_by_invoice,
)

# RUT invoice: total 10 000, deduction 3 000 on 1513, customer share 7 000.
RUT = {"deduction_total": 3000, "deduction_reclaimed_total": 0}


def item(status: str, decided: Any, entry_date: str | None = None) -> dict[str, Any]:
  return {"request_status": status, "decided_amount": decided, "settlement_entry_date": entry_date}


class TestSkatteverketSettled:
  def test_is_0_without_settled_begaran_items(self) -> None:
    assert skatteverket_settled(RUT, []) == 0

  def test_counts_the_whole_deduction_for_a_begaran_paid_in_full_ore_included(self) -> None:
    """The request asks for whole kronor (2 999), the payout also clears the öre the invoice carried on 1513."""
    with_ore = {"deduction_total": D("2999.6"), "deduction_reclaimed_total": 0}
    assert skatteverket_settled(with_ore, [item("paid", 2999)]) == D("2999.6")

  def test_counts_the_decided_amount_of_a_partly_paid_begaran(self) -> None:
    assert skatteverket_settled(RUT, [item("partially_paid", 2000)]) == 2000

  def test_reads_a_missing_decided_amount_as_nothing_paid(self) -> None:
    assert skatteverket_settled(RUT, [item("partially_paid", None)]) == 0

  def test_counts_a_paid_begaran_as_the_deduction_not_reclaimed(self) -> None:
    assert skatteverket_settled({"deduction_total": 3000, "deduction_reclaimed_total": 1000}, [item("paid", 2000)]) == 2000

  def test_never_exceeds_the_claim_when_a_re_request_after_a_partial_payout_is_paid(self) -> None:
    assert skatteverket_settled(RUT, [item("partially_paid", 2000), item("paid", 1000)]) == 3000

  def test_is_0_for_an_invoice_without_a_deduction(self) -> None:
    assert skatteverket_settled({"deduction_total": 0}, [item("paid", 100)]) == 0
    assert skatteverket_settled({"deduction_total": None}, []) == 0


class TestOpenSkatteverketShare:
  def test_is_the_whole_deduction_while_the_begaran_is_unsettled(self) -> None:
    assert open_skatteverket_share(RUT, 0) == 3000

  def test_is_0_once_skatteverket_has_paid_it_all(self) -> None:
    assert open_skatteverket_share(RUT, 3000) == 0

  def test_is_the_refused_remainder_after_a_partial_payout_until_reclaimed(self) -> None:
    assert open_skatteverket_share(RUT, 2000) == 1000
    assert open_skatteverket_share({"deduction_total": 3000, "deduction_reclaimed_total": 1000}, 2000) == 0

  def test_leaves_out_the_reclaimed_part_which_is_the_customers_again(self) -> None:
    assert open_skatteverket_share({"deduction_total": 3000, "deduction_reclaimed_total": 500}, 0) == 2500

  def test_accepts_numeric_strings_and_rounds_to_the_ore(self) -> None:
    assert open_skatteverket_share({"deduction_total": "1234.56", "deduction_reclaimed_total": "0.01"}, 0) == D("1234.55")

  def test_is_0_without_a_deduction_and_never_negative(self) -> None:
    assert open_skatteverket_share({"deduction_total": 0}, 0) == 0
    assert open_skatteverket_share({"deduction_total": D("NaN")}, 0) == 0
    assert open_skatteverket_share(RUT, 5000) == 0


class TestOutstandingLessPayouts:
  def test_returns_the_outstanding_untouched_when_nothing_was_paid_out(self) -> None:
    assert outstanding_less_payouts(D("100.1"), None) == D("100.1")
    assert outstanding_less_payouts(D("100.1"), 0) == D("100.1")

  def test_subtracts_the_payouts(self) -> None:
    assert outstanding_less_payouts(3000, 2000) == 1000


class TestLiveReceivableOutstanding:
  def test_reads_a_paid_invoice_with_a_deduction_as_its_open_skatteverket_share(self) -> None:
    paid = {**RUT, "status": "paid"}
    assert live_receivable_outstanding(paid, 3000, None) == 3000
    assert live_receivable_outstanding(paid, 3000, 2000) == 1000
    assert live_receivable_outstanding(paid, 3000, 3000) == 0

  def test_ignores_paid_amount_on_a_paid_invoice_with_a_deduction(self) -> None:
    """total - paid_amount says 0 (paid_amount = total), the claim is still open."""
    assert live_receivable_outstanding({**RUT, "status": "paid"}, 0, None) == 3000

  def test_subtracts_the_payouts_from_an_open_invoice(self) -> None:
    reclaimed = {"deduction_total": 3000, "deduction_reclaimed_total": 1000, "status": "partially_paid"}
    assert live_receivable_outstanding(reclaimed, 3000, 2000) == 1000

  def test_leaves_an_invoice_without_a_deduction_exactly_as_it_was(self) -> None:
    assert live_receivable_outstanding({"status": "sent", "deduction_total": 0}, D("1234.5"), None) == D("1234.5")
    assert live_receivable_outstanding({"status": "paid", "deduction_total": None}, 0, None) == 0


class TestSkatteverketSettledByInvoice:
  def test_reads_nothing_for_invoices_without_a_deduction(self) -> None:
    invoices = [
      {"id": "plain", "deduction_total": 0, "payout_items": [item("paid", 100, "2025-05-10")]},
      {"id": "null", "deduction_total": None},
    ]
    assert skatteverket_settled_by_invoice(invoices) == {}

  def test_sums_each_invoices_settled_items(self) -> None:
    invoices = [
      {"id": "inv-paid", **RUT, "payout_items": [item("paid", 3000, "2025-05-10")]},
      {"id": "inv-part", **RUT, "payout_items": [item("partially_paid", 2000, "2025-05-10")]},
      {"id": "inv-open", **RUT, "payout_items": []},
      {"id": "plain", "deduction_total": 0, "payout_items": None},
    ]
    assert skatteverket_settled_by_invoice(invoices) == {"inv-paid": 3000, "inv-part": 2000}

  def test_counts_only_payouts_dated_on_or_before_the_as_of_date_and_none_it_cannot_date(self) -> None:
    def invoice(entry_date: str | None) -> list[dict[str, Any]]:
      return [{"id": "inv-1", **RUT, "payout_items": [item("paid", 3000, entry_date)]}]

    assert skatteverket_settled_by_invoice(invoice("2025-05-10"), "2025-05-09") == {}
    assert skatteverket_settled_by_invoice(invoice("2025-05-10"), "2025-05-10") == {"inv-1": 3000}
    assert skatteverket_settled_by_invoice(invoice(None), "2025-05-10") == {}
    # Live, every settled item counts.
    assert skatteverket_settled_by_invoice(invoice(None)) == {"inv-1": 3000}
