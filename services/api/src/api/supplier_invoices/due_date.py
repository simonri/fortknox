"""src/lib/supplier-invoices/due-date.ts: the supplier's payment terms.

Ported ahead by parties.delta.02 (stubs/parties.csv): the supplier register's create reads supplierPaymentTermsDays.
resolveSupplierInvoiceDueDate comes with purchasing.api.09."""

from typing import Any

DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS = 30


def supplier_payment_terms_days(raw_terms: Any) -> int:
  """The supplier's payment terms in whole days: the card's value when it is a non-negative integer (0 = betalning
  direkt), else 30."""
  if isinstance(raw_terms, bool) or not isinstance(raw_terms, int | float) or raw_terms != int(raw_terms) or raw_terms < 0:
    return DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS
  return int(raw_terms)
