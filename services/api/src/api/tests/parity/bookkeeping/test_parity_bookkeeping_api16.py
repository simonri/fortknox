"""bookkeeping.api.16 part 1 against Node: voucher-display-amount.ts over seeded vouchers, and isBankRangeAccount
(banking's booking-duplicate-detection.ts, copied for the voucher duplicate check) over every four-digit account
(docs/port/tools/parity/record_bookkeeping_api16.py)."""

from typing import Any

from api.bookkeeping.voucher_display_amount import voucher_display_amount
from api.transactions.booking_duplicate import is_bank_range_account


def test_voucher_display_amount_matches_ts(parity_fixture, assert_parity) -> None:
  def port(entry: dict[str, Any]) -> dict[str, Any]:
    shown = voucher_display_amount(entry)
    return {"amount": shown.amount, "debitTotal": shown.debit_total, "basis": shown.basis}

  assert_parity(port, parity_fixture("bookkeeping/api16_voucher_display_amount.expected.json.gz"))


def test_is_bank_range_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_bank_range_account, parity_fixture("bookkeeping/api16_is_bank_range_account.expected.json.gz"))
