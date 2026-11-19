"""src/lib/invoices/invoice-customer.ts (ported early by invoicing.api.01)."""

from collections.abc import Mapping
from typing import Any

_ABSENT = object()


def invoice_lacks_customer(invoice: Mapping[str, Any]) -> bool:
  """Whether an invoice row positively has no customer (crm#263): customer_id or the customer join is null. Only
  null counts; an absent key means the caller did not select it, which says nothing about the row."""
  return invoice.get("customer_id", _ABSENT) is None or invoice.get("customer", _ABSENT) is None
