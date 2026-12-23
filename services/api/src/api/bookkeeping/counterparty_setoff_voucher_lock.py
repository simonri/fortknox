"""The storno service's refusal of a rättelse of a kvittning voucher (port of
src/lib/core/bookkeeping/counterparty-setoff-voucher-lock.ts, bookkeeping.api.16; ported early by
bookkeeping.delta.28). It lives in the kernel because the storno service raises it; the set-off feature re-exports it."""


class SetoffVoucherLockedError(Exception):
  """A correction or redating of a set-off voucher. The set-off row, both invoices and their payment rows name the
  voucher's amount and date, so the only sanctioned way back is a storno of the whole voucher, which restores both
  invoices."""

  code = "SETOFF_VOUCHER_LOCKED"

  def __init__(self) -> None:
    super().__init__("A set-off voucher is not corrected in place; reverse it and book the set-off again")
