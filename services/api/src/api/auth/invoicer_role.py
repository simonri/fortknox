"""The invoicing-only company role: `invoicer`, shown as "Fakturering" (port of src/lib/auth/invoicer-role.ts).

Someone who makes quotes and invoices but must not see payroll, the ledger or the bank (crm#1014, accounted#39).
Hiding payroll from a member cannot hold: a salary voucher is an ordinary verifikat and the bank feed shows each net
salary. So the role starts from nothing and is given back only what invoicing needs.

The enforcement, layer by layer, in Accounted: the database's membership checks left the role out; withRouteContext
refused a route outside INVOICER_ROUTES with 403; the dashboard layout redirected a page outside INVOICER_PAGES to
INVOICER_HOME; API keys and MCP allowed only INVOICER_API_SCOPES. This module is the data and the matchers each layer
reads. Paths are Accounted's, `/api` included, `[id]` for a uuid segment. tests/auth/test_invoicer_role.py pins every
list, so a route or page joins only through a reviewed edit of that test.
"""

import re
from typing import Literal

from api.api_keys.scope_catalog import ApiKeyScope

INVOICER_ROLE = "invoicer"


def is_invoicer_role(role: str | None) -> bool:
  return role == INVOICER_ROLE


def is_bookkeeping_writer_role(role: str | None) -> bool:
  """Roles that keep the books: they may write anywhere the company is open to writes. Viewer reads everything and
  writes nothing; invoicer reaches only the invoicing area."""
  return role in ("owner", "admin", "member")


def is_attest_role(role: str | None) -> bool:
  """Roles whose attest of a supplier invoice counts where the company's attest policy names them: those who keep the
  books, and viewer, who can say yes or no to paying an invoice and change nothing else (crm#1569). Invoicer never
  attests. The database's supplier_invoice_attest_ruling holds the same roles."""
  return is_bookkeeping_writer_role(role) or role == "viewer"


# The API key and MCP scopes an invoicer membership may use: customers, invoices (quotes and orders included) and
# articles.
INVOICER_API_SCOPES: tuple[ApiKeyScope, ...] = (
  "customers:read",
  "customers:write",
  "invoices:read",
  "invoices:draft",
  "invoices:write",
  "articles:read",
  "articles:write",
)


def role_allows_scope(role: str | None, scope: ApiKeyScope | Literal["authenticated"] | None) -> bool:
  """May a membership with this role use a door that requires `scope`? Every role but invoicer may (the key's own
  scopes still apply). An invoicer may only use INVOICER_API_SCOPES; a door with no scope or one that only needs any
  valid key ('authenticated') is refused, since neither says it stays inside the invoicing area."""
  if not is_invoicer_role(role):
    return True
  return scope is not None and scope != "authenticated" and scope in INVOICER_API_SCOPES


type InvoicerRouteAccess = Literal["scoped", "session"]

# Every dashboard API route an invoicer may call, as `METHOD /api/path`. `scoped`: Accounted ran the handler on a
# company-scoped service client, because the route writes (the role wrote nothing through its own session) or books
# the invoice's voucher when sending. `session`: a read on the user's own session.
INVOICER_ROUTES: dict[str, InvoicerRouteAccess] = {
  "GET /api/invoices": "session",
  "POST /api/invoices": "scoped",
  "PATCH /api/invoices/[id]": "scoped",
  "DELETE /api/invoices/[id]": "scoped",
  "POST /api/invoices/[id]/send": "scoped",
  # Numbers a draft the role saved: what POST /api/invoices does when it creates the invoice numbered. Books nothing.
  "POST /api/invoices/[id]/finalize": "scoped",
  # Issues without sending: books what send books, never more. The route refuses the role paid_at_issue, which would
  # also register a payment.
  "POST /api/invoices/[id]/mark-sent": "scoped",
  # The delivery history (masked recipients).
  "GET /api/invoices/[id]/deliveries": "session",
  # The archived PDF of a delivery of this invoice, and nothing else in the document archive.
  "GET /api/invoices/[id]/archived-pdf": "scoped",
  "POST /api/invoices/[id]/convert": "scoped",
  "POST /api/invoices/[id]/convert-to-order": "scoped",
  "POST /api/invoices/[id]/quote-status": "scoped",
  "GET /api/invoices/[id]/pdf": "scoped",
  "POST /api/invoices/preview-pdf": "scoped",
  "POST /api/invoices/preview-email": "scoped",
  "GET /api/invoices/next-number": "scoped",
  "GET /api/customers": "session",
  "POST /api/customers": "scoped",
  "GET /api/customers/[id]": "session",
  "PATCH /api/customers/[id]": "scoped",
  "DELETE /api/customers/[id]": "scoped",
  "GET /api/articles": "session",
  "POST /api/articles": "scoped",
  "GET /api/articles/[id]": "session",
  "PATCH /api/articles/[id]": "scoped",
  "DELETE /api/articles/[id]": "scoped",
  "GET /api/sales-orders": "session",
  "POST /api/sales-orders": "scoped",
  "GET /api/sales-orders/[id]": "session",
  "PATCH /api/sales-orders/[id]": "scoped",
  "DELETE /api/sales-orders/[id]": "scoped",
  "POST /api/sales-orders/[id]/transition": "scoped",
  "POST /api/sales-orders/[id]/create-invoice": "scoped",
  "GET /api/settings": "session",
  "POST /api/vat/validate": "session",
  "GET /api/currency/rate": "session",
  # Fortknox-only: the invoice and quote list pages' reads, which ran on the role's own session through supabase-js
  # (api.invoices.list_reads answers only what its *_select_invoicer policies returned).
  "GET /api/invoices/list-rows": "session",
  "GET /api/invoices/deduction-facts": "session",
  "GET /api/invoices/register-facts": "session",
  "GET /api/invoices/collection-cases": "session",
  "GET /api/invoices/register-coverage": "session",
  # Fortknox-only: the invoice page's reads, likewise (api.invoices.detail_reads; the edit page reads the first).
  "GET /api/invoices/[id]": "session",
  "GET /api/invoices/[id]/related": "session",
  "GET /api/invoices/[id]/reminders": "session",
  "GET /api/invoices/[id]/payments": "session",
  "GET /api/invoices/[id]/payment-vouchers": "session",
  "GET /api/invoices/[id]/rot-rut-payout-items": "session",
  # Fortknox-only: the invoice editor's reads and its confirm's voucher, computed in the browser in Accounted
  # (api.invoices.editor_reads).
  "GET /api/invoices/count": "session",
  "GET /api/invoices/deduction-history": "session",
  "POST /api/invoices/editor/voucher-preview": "session",
  # Fortknox-only: the send dialog's verifikat, computed in the browser in Accounted. It reads nothing: the rows are the
  # invoice the caller sends.
  "POST /api/invoices/send-proposal": "session",
}

# Where an invoicer lands, and where a page outside INVOICER_PAGES sends them.
INVOICER_HOME = "/invoices"

# Every dashboard page an invoicer may open, `[id]` for a uuid path segment.
INVOICER_PAGES: tuple[str, ...] = (
  "/invoices",
  "/invoices/new",
  "/invoices/[id]",
  "/invoices/[id]/edit",
  "/quotes",
  "/customers",
  "/customers/[id]",
  "/articles",
  "/articles/[id]",
  "/sales-orders",
  "/sales-orders/new",
  "/sales-orders/[id]",
  "/sales-orders/[id]/edit",
  "/settings/account",
)

_UUID_SEGMENT = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def _pattern(path: str) -> re.Pattern[str]:
  # JS `$` matches only at the end, Python's also before a final newline: \Z is the JS anchor.
  return re.compile("^" + _UUID_SEGMENT.join(re.escape(part) for part in path.split("[id]")) + r"/?\Z")


_ROUTE_MATCHERS = [(key.split(" ")[0], _pattern(key.split(" ")[1]), access) for key, access in INVOICER_ROUTES.items()]
_PAGE_MATCHERS = [_pattern(page) for page in INVOICER_PAGES]


def invoicer_route_access(method: str, pathname: str) -> InvoicerRouteAccess | None:
  """How an invoicer may reach this request, or None when the route is outside the allowlist."""
  upper = method.upper()
  return next((access for m, pattern, access in _ROUTE_MATCHERS if m == upper and pattern.match(pathname)), None)


def is_invoicer_page_path(pathname: str) -> bool:
  """May an invoicer open this dashboard page?"""
  return any(pattern.match(pathname) for pattern in _PAGE_MATCHERS)


def invoicer_page_redirect(role: str | None, pathname: str) -> str | None:
  """Where a dashboard render sends a member with this role in the active company: INVOICER_HOME for an invoicer on a
  page outside INVOICER_PAGES, otherwise None (the page renders). An empty or unknown path counts as outside, so a lost
  pathname sends an invoicer home, never further in."""
  return INVOICER_HOME if is_invoicer_role(role) and not is_invoicer_page_path(pathname) else None
