"""Booking customer payments without a person (src/lib/invoices/customer-payment-auto-book.ts).

Typed stub (RULINGS 1) of depositSplitBooking only, needed by platform.api.09
(api.common.composition.deposit_split_booking); invoicing.api.23 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.deposit_split_booking import DepositSplitBooking

_SOURCE = "src/lib/invoices/customer-payment-auto-book.ts:depositSplitBooking"

DEPOSIT_SPLIT_BOOKING = DepositSplitBooking(
  is_on=port_stub_callable(_SOURCE),
  allocations=port_stub_callable(_SOURCE),
  book=port_stub_callable(_SOURCE),
)
