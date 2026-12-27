"""Codes of the set-off (kvittning) services (port of src/lib/invoices/counterparty-setoff/errors.ts). Each is registered with its
Swedish and English words in the structured error registry, so the routes, the operations and get_error_message() translate them
the same way. api.parties.setoff_rpc.book_counterparty_setoff answers the same codes for the refusals it re-checks under its row
locks.
"""

from typing import Literal

from api.bookkeeping.counterparty_setoff_voucher_lock import SetoffVoucherLockedError as SetoffVoucherLockedError

type SetoffErrorCode = Literal[
  "SETOFF_DISABLED",
  "SETOFF_FORBIDDEN",
  "SETOFF_INVALID_REQUEST",
  "SETOFF_INVOICE_NOT_FOUND",
  "SETOFF_SUPPLIER_INVOICE_NOT_FOUND",
  "SETOFF_INVOICE_NOT_ELIGIBLE",
  "SETOFF_SUPPLIER_INVOICE_NOT_ELIGIBLE",
  "SETOFF_INVOICE_NOT_OPEN",
  "SETOFF_SUPPLIER_INVOICE_NOT_OPEN",
  "SETOFF_CURRENCY_UNSUPPORTED",
  "SETOFF_DEDUCTION_UNSUPPORTED",
  "SETOFF_INVOICE_NOT_BOOKED",
  "SETOFF_NO_PARTY",
  "SETOFF_PARTY_MISMATCH",
  "SETOFF_COLLECTION_OPEN",
  "SETOFF_PAYMENT_IN_FLIGHT",
  "SETOFF_INVALID_AMOUNT",
  "SETOFF_AMOUNT_EXCEEDS_REMAINING",
  "SETOFF_DATE_INVALID",
  "SETOFF_NO_FISCAL_PERIOD",
  "SETOFF_PERIOD_LOCKED",
  "SETOFF_LEDGER_MISMATCH",
  "SETOFF_RACE",
  "SETOFF_BOOKING_FAILED",
  "SETOFF_PARTY_NOT_FOUND",
]


class SetoffReversalRefusedError(Exception):
  """A storno of a set-off voucher whose invoices have moved on since (one was credited or written off): restoring the set-off would
  contradict them. Raised by reverse_entry() before anything is posted."""

  code = "SETOFF_REVERSAL_BLOCKED"

  def __init__(self) -> None:
    super().__init__("One of the set-off invoices has been credited or written off since; the set-off cannot be reversed")
