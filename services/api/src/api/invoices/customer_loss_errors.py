"""The kundförlust services' refusals (port of src/lib/customer-loss/errors.ts). Each code is registered with its Swedish and
English words in the structured error registry, so the route and the operation translate them the same way.

A CustomerLossOutcome is `{ok: True, writeOffId, journalEntryId, invoiceStatus, amount}` (`amount`: the part of the claim the decision
concerns, VAT included) or `{ok: False, code, details?}`.
"""

from typing import Any, Literal

from api.bookkeeping.customer_loss_voucher_lock import CustomerLossVoucherLockedError as CustomerLossVoucherLockedError

type CustomerLossErrorCode = Literal[
  "CUSTOMER_LOSS_DISABLED",
  "CUSTOMER_LOSS_FORBIDDEN",
  "CUSTOMER_LOSS_INVOICE_NOT_FOUND",
  "CUSTOMER_LOSS_INVOICE_NOT_OPEN",
  "CUSTOMER_LOSS_CURRENCY_UNSUPPORTED",
  "CUSTOMER_LOSS_DEDUCTION_UNSUPPORTED",
  "CUSTOMER_LOSS_INVOICE_NOT_BOOKED",
  "CUSTOMER_LOSS_DOUBTFUL_NOT_BOOKED",
  "CUSTOMER_LOSS_LEDGER_MISMATCH",
  "CUSTOMER_LOSS_ALREADY_RESERVED",
  "CUSTOMER_LOSS_EVIDENCE_REQUIRED",
  "CUSTOMER_LOSS_EVIDENCE_NOT_FOUND",
  "CUSTOMER_LOSS_NOT_WRITTEN_OFF",
  "CUSTOMER_LOSS_RECOVERY_EXCEEDS",
  "CUSTOMER_LOSS_RECOVERY_CASE_OPEN",
  "CUSTOMER_LOSS_RECOVERY_NOT_BOOKED",
  "CUSTOMER_LOSS_NO_FISCAL_PERIOD",
  "CUSTOMER_LOSS_RACE",
  "CUSTOMER_LOSS_RECORD_FAILED",
]

type CustomerLossOutcome = dict[str, Any]


def refused(code: CustomerLossErrorCode, details: dict[str, Any] | None = None) -> CustomerLossOutcome:
  return {"ok": False, "code": code} | ({"details": details} if details is not None else {})


class CustomerLossReversalRefusedError(Exception):
  """A storno of a kundförlust voucher that is not the invoice's latest live decision (a recovery still stands on a konstaterad
  write-off, say). Raised by reverse_entry() before anything is posted."""

  code = "CUSTOMER_LOSS_ANNUL_NOT_LATEST"

  def __init__(self) -> None:
    super().__init__("A later customer loss decision on the invoice must be reversed first")
