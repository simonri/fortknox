"""The verifikat that booked a Fortnox supplier invoice, as the invoice names it (port of
src/lib/providers/fortnox/supplier-invoice-voucher.ts, ported early by import_export.api.03).

Fortnox names it in `Vouchers`: references with Series, Number, Year (Fortnox's financial-year id) and a ReferenceType.
The one with ReferenceType SUPPLIERINVOICE is the booking; the others are the payments and accruals that came after it.
The list form and the detail form both carry `Vouchers`.

A supplier invoice also has top-level VoucherSeries, VoucherNumber and VoucherYear, but Fortnox fills them only in the
response to the bookkeep action, not when the invoice is read (the customer invoice is different). Reading only those
found no booking voucher for any of 61,795 migrated supplier invoices, so they are read here only when `Vouchers` names no
booking at all. Several SUPPLIERINVOICE references are not guessed between: None, the same as none.
"""

from typing import Any, Final, NamedTuple

_BOOKING_REFERENCE: Final = "SUPPLIERINVOICE"
_PAYMENT_REFERENCE: Final = "SUPPLIERPAYMENT"


class FortnoxVoucherParts(NamedTuple):
  """The voucher's parts as Fortnox sent them; each caller parses them its own way."""

  series: Any
  number: Any
  year: Any


def _vouchers(raw: dict[str, Any], reference: str) -> list[FortnoxVoucherParts]:
  vouchers = raw.get("Vouchers")
  return [
    FortnoxVoucherParts(voucher.get("Series"), voucher.get("Number"), voucher.get("Year"))
    for voucher in (vouchers if isinstance(vouchers, list) else [])
    if isinstance(voucher, dict) and voucher.get("ReferenceType") == reference
  ]


def fortnox_supplier_invoice_booking_parts(raw: dict[str, Any]) -> FortnoxVoucherParts | None:
  bookings = _vouchers(raw, _BOOKING_REFERENCE)
  if bookings:
    return bookings[0] if len(bookings) == 1 else None
  if raw.get("VoucherNumber") is None:
    return None
  return FortnoxVoucherParts(raw.get("VoucherSeries"), raw["VoucherNumber"], raw.get("VoucherYear"))


def fortnox_supplier_invoice_payment_parts(raw: dict[str, Any]) -> list[FortnoxVoucherParts]:
  """Every voucher that paid the invoice."""
  return _vouchers(raw, _PAYMENT_REFERENCE)


def fortnox_supplier_invoice_cash_booking_parts(raw: dict[str, Any]) -> FortnoxVoucherParts | None:
  """The payment that booked a kontantmetod supplier invoice, for its file only.

  Under kontantmetoden (BFL 5 kap 2 § tredje stycket) Fortnox books a supplier invoice when it is paid: cost, VAT and
  bank go on the payment voucher, and the invoice names no SUPPLIERINVOICE voucher at all. That payment verifikat records
  the purchase, and the received invoice is its verifikation (BFL 5 kap 6 §), so the invoice's file belongs on it.

  This is the candidate only: the invoice's one payment when it names no SUPPLIERINVOICE voucher (a booking that could not
  be singled out is never replaced by a payment). The caller takes it only when the payment's financial year is
  kontantmetod, the invoice is settled to the öre and Fortnox does not mark it booked, so a faktureringsmetod payment, a
  first instalment, a part refund of a credit note or a payment Fortnox later took back never gets the file. Never the
  invoice's registration: the migration's registration link reads the booking alone."""
  if _vouchers(raw, _BOOKING_REFERENCE):
    return None
  payments = fortnox_supplier_invoice_payment_parts(raw)
  return payments[0] if len(payments) == 1 else None
