"""The open customer invoices as the bank side asks for them (port of src/lib/composition/open-invoices.ts; contract
api.transactions.open_invoices). The answer lives with the invoice blocks."""

from api.invoices.bank_open_invoices import BANK_OPEN_INVOICES
from api.transactions.open_invoices import OpenInvoices

OPEN_INVOICES: OpenInvoices = BANK_OPEN_INVOICES
