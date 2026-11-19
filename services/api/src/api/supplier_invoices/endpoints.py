"""The /supplier-invoices routes (purchasing). The endpoint modules register on api.supplier_invoices.router in path
order: the static paths before /supplier-invoices/{id}, which would otherwise take them as an id."""

from api.supplier_invoices import lookup_endpoints  # noqa: F401 - registers /exists and /lifecycle
from api.supplier_invoices import payment_batch_endpoints  # noqa: F401 - registers the /payment-batches routes
from api.supplier_invoices.router import router

__all__ = ["router"]
