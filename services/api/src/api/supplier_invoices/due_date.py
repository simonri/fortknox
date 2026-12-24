"""src/lib/supplier-invoices/due-date.ts: the supplier's payment terms.

Ported ahead by parties.delta.02 (stubs/parties.csv): the supplier register's create reads supplierPaymentTermsDays.
resolveSupplierInvoiceDueDate came with purchasing.delta.10 (create.ts)."""

from typing import Any

from api.common.dates import invoice_due_date

DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS = 30


def supplier_payment_terms_days(raw_terms: Any) -> int:
  """The supplier's payment terms in whole days: the card's value when it is a non-negative integer (0 = betalning
  direkt), else 30."""
  if isinstance(raw_terms, bool) or not isinstance(raw_terms, int | float) or raw_terms != int(raw_terms) or raw_terms < 0:
    return DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS
  return int(raw_terms)


def resolve_supplier_invoice_due_date(given_due_date: Any, invoice_date: str, supplier_terms: Any) -> str:
  """A supplier invoice's due date: the one the caller gave, else the invoice date plus the supplier's payment terms."""
  if given_due_date:
    return str(given_due_date)
  return invoice_due_date(invoice_date, supplier_payment_terms_days(supplier_terms))
