"""The statuses Kreditera is offered in (port of src/lib/bookkeeping/creditable-statuses.ts).

The customer credit service refuses every other status, and the invoice pages and the voucher owner offer Kreditera on
exactly these, so no surface sends someone to a credit the invoice will not take. In the ledger kernel beside the other
invoice booking rules, so the kernel reads it without reaching into the invoicing module.
"""

CREDITABLE_INVOICE_STATUSES: tuple[str, ...] = ("sent", "paid", "overdue")

# A supplier invoice is credited from its page once it has passed attest and nothing of it is paid yet: a part-paid
# invoice is settled with the supplier first.
CREDITABLE_SUPPLIER_INVOICE_STATUSES: tuple[str, ...] = ("approved", "overdue")


def is_creditable_invoice_status(status: str | None) -> bool:
  return status in CREDITABLE_INVOICE_STATUSES


def is_creditable_supplier_invoice_status(status: str | None) -> bool:
  return status in CREDITABLE_SUPPLIER_INVOICE_STATUSES
