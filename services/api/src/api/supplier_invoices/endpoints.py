"""The /supplier-invoices routes (purchasing). The endpoint modules register on api.supplier_invoices.router; the static
paths (/exists, /lifecycle, /payment-batches/...) must match before /supplier-invoices/{invoice_id}, which would
otherwise take them as an id, so the {invoice_id} routes are moved behind the rest whatever the import order."""

from api.supplier_invoices import (
  action_endpoints,  # noqa: F401 - registers /{id}/approve, /bank-entered, /book, /credit, /uncredit, /items/{item_id}
  attest_endpoints,  # noqa: F401 - registers /{id}/attestations, /{id}/reject and the /attest-policy routes
  attest_link_endpoints,  # noqa: F401 - registers the public /attest/lista/{token} and /attest/{token} routes
  invoice_endpoints,  # noqa: F401 - registers the collection and /{id} GET/PUT/DELETE
  lookup_endpoints,  # noqa: F401 - registers /exists and /lifecycle
  mark_paid_endpoints,  # noqa: F401 - registers /{id}/mark-paid and /{id}/mark-paid/preview
  payee_endpoints,  # noqa: F401 - registers /{id}/payee, /payee-alerts and /bank-held-payments
  payment_batch_endpoints,  # noqa: F401 - registers the /payment-batches routes
  self_billing_endpoints,  # noqa: F401 - registers /{id}/self-billing-pdf
  voucher_link_endpoints,  # noqa: F401 - registers /{id}/voucher-candidates, /{id}/link-to-voucher and /{id}/unlink-voucher
)
from api.supplier_invoices.router import router

# A stable sort: the static paths keep their order and go first, the {invoice_id} routes keep theirs and follow.
router.routes.sort(key=lambda route: "{invoice_id}" in getattr(route, "path", ""))

__all__ = ["router"]
