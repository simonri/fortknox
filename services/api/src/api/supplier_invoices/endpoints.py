"""The /supplier-invoices routes (purchasing). The endpoint modules register on api.supplier_invoices.router in path
order: the static paths before /supplier-invoices/{id}, which would otherwise take them as an id."""

from api.supplier_invoices import (
  action_endpoints,  # noqa: F401 - registers /{id}/approve, /bank-entered, /book, /credit, /uncredit, /items/{item_id}
  invoice_endpoints,  # noqa: F401 - registers the collection and /{id} GET/PUT/DELETE (after the static paths)
  lookup_endpoints,  # noqa: F401 - registers /exists and /lifecycle
  payment_batch_endpoints,  # noqa: F401 - registers the /payment-batches routes
  voucher_link_endpoints,  # noqa: F401 - registers /{id}/voucher-candidates and /{id}/link-to-voucher (after the static paths)
)
from api.supplier_invoices.router import router

__all__ = ["router"]
