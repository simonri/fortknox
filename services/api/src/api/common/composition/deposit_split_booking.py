"""Booking a Bankgirot deposit split without a person, as ingest asks for it (port of
src/lib/composition/deposit-split-booking.ts; contract api.transactions.deposit_split_booking). Imported by ingest alone;
the answer lives with the invoice blocks."""

from api.invoices.customer_payment_auto_book import DEPOSIT_SPLIT_BOOKING as _INVOICES_DEPOSIT_SPLIT_BOOKING
from api.transactions.deposit_split_booking import DepositSplitBooking

DEPOSIT_SPLIT_BOOKING: DepositSplitBooking = _INVOICES_DEPOSIT_SPLIT_BOOKING
