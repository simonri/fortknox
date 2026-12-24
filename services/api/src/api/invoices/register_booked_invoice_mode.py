"""src/lib/invoices/register-booked-invoice-mode.ts: the marker a staged operation carries when it registers an invoice
that is already booked instead of creating one that gets booked. Value stub for purchasing.api.10 (RULINGS 1);
invoicing.api.26 ports the rest of the file."""

from typing import Literal

type RegisterBookedInvoiceMode = Literal["register_booked"]

REGISTER_BOOKED_INVOICE_MODE: RegisterBookedInvoiceMode = "register_booked"
