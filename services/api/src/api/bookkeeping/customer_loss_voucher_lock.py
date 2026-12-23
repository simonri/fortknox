"""The storno service's refusal of a rättelse of a kundförlust voucher (port of
src/lib/core/bookkeeping/customer-loss-voucher-lock.ts, bookkeeping.api.16; ported early by bookkeeping.delta.28). It
lives in the kernel because the storno service raises it; the kundförlust feature re-exports it."""


class CustomerLossVoucherLockedError(Exception):
  """A correction or redating of a kundförlust voucher. The decision row names its voucher's amounts and date, so the
  only sanctioned way back is a storno of the whole voucher and a new decision."""

  code = "CUSTOMER_LOSS_VOUCHER_LOCKED"

  def __init__(self) -> None:
    super().__init__("A customer loss voucher is not corrected in place; reverse it and book the decision again")
