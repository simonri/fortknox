"""Payment terms of a customer invoice: invoice_terms_for of src/lib/invoices/due-date.ts, invoicing's (invoicing.api.23),
copied by parties.delta.03 for resolve_default_payment_terms (stubs/parties.csv). load_invoice_terms is still to port."""

from typing import Any


def _is_whole_days(value: Any) -> bool:
  # typeof value === 'number' && Number.isInteger(value) && value >= 0
  return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0 and float(value).is_integer()


def invoice_terms_for(customer_terms: Any, company_default: Any) -> int:
  """The customer's terms, then the company default, then 30. 0 on the card is betalning direkt (#2070), a choice, not
  "unset". The company setting takes no 0: its form stores 30 for one."""
  if _is_whole_days(customer_terms):
    return int(customer_terms)
  return int(company_default) if _is_whole_days(company_default) and company_default > 0 else 30
