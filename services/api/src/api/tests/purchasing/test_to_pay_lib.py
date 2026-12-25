"""Port of src/lib/supplier-invoices/__tests__/to-pay.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
from api.supplier_invoices.to_pay import waits_to_be_paid


def _invoice(**over: Any) -> dict[str, Any]:
  return {
    "status": "registered",
    "is_credit_note": False,
    "remaining_amount": Decimal("1000"),
    "auto_debit": False,
    **over,
  }


class TestWaitsToBePaid:
  @pytest.mark.parametrize("status", ["registered", "approved", "overdue", "partially_paid"])
  def test_an_invoice_with_money_left_waits_to_be_paid(self, status: str) -> None:
    assert waits_to_be_paid(_invoice(status=status), at_the_bank=False, waits_for_attest=False) is True

  def test_an_unattested_invoice_waits_when_no_attest_policy_holds_it(self) -> None:
    assert waits_to_be_paid(_invoice(status="registered"), at_the_bank=False, waits_for_attest=False) is True

  @pytest.mark.parametrize(
    "over",
    [
      pytest.param({"status": "paid"}, id="paid"),
      pytest.param({"status": "credited"}, id="credited"),
      pytest.param({"is_credit_note": True}, id="a credit note"),
      pytest.param({"remaining_amount": Decimal("0.004")}, id="nothing left"),
      pytest.param({"auto_debit": True}, id="debited by the supplier itself"),
    ],
  )
  def test_does_not_wait_to_be_paid(self, over: dict[str, Any]) -> None:
    assert waits_to_be_paid(_invoice(**over), at_the_bank=False, waits_for_attest=False) is False

  def test_an_invoice_at_the_bank_or_held_by_the_attest_policy_does_not_wait(self) -> None:
    assert waits_to_be_paid(_invoice(), at_the_bank=True, waits_for_attest=False) is False
    assert waits_to_be_paid(_invoice(), at_the_bank=False, waits_for_attest=True) is False

  def test_a_row_read_without_its_amount_counts_as_owed(self) -> None:
    unread = _invoice()
    del unread["remaining_amount"]
    assert waits_to_be_paid(unread, at_the_bank=False, waits_for_attest=False) is True
    assert waits_to_be_paid(_invoice(remaining_amount=None), at_the_bank=False, waits_for_attest=False) is True
